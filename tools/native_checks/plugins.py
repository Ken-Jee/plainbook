from __future__ import annotations
import argparse
from datetime import date
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import mock


def run(reference:Path,binary:Path):
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0,str(reference.resolve()))
    from moneyhub_oss import fixture
    from moneyhub_oss.config import Config
    from moneyhub_oss.server import make_server
    from tools.native_contracts import native_factory
    records=[]
    with tempfile.TemporaryDirectory(prefix="money-plugins-",dir="/tmp") as tmp:
        root=Path(tmp);bank=root/"bank.sqlite";fixture.build(bank,date(2030,6,15))
        good='''import sys\nfrom moneyhub_oss.intake.parsers import ParseResult\ncalls=0\ndef route(view, query):\n global calls\n calls+=1\n data=view.data()\n return {"calls":calls,"year":data["as_of"].year,"has_taxonomy":bool(data["tax"].nodes),"transactions":len(data["txns"]),"query":query,"native_core":"moneyhub_oss.api" not in sys.modules}\ndef command(args,cfg):\n print("plugin command "+"|".join(args))\n return 7\nclass Parser:\n name="plugin-document"\n version="1"\n def detect(self,path):return 0.75\n def parse(self,path):return ParseResult(rows=[{"biller":"Synthetic","amount_due_cents":123}],schema_version=1,kind="bill")\nclass Bill:\n name="plugin-bill"\n version="1"\n def detect(self,text):return 0.8\n def parse(self,text):return {"biller":"Synthetic","amount_due_cents":123}\ndef register(registry):\n registry.add_command("plug-report",command,"synthetic command")\n registry.add_route("probe",route,permission="owner.financial.read")\n registry.add_parser(Parser())\n registry.add_bill_template(Bill())\n'''
        (root/"mhp_native_good.py").write_text(good)
        (root/"mhp_native_broken.py").write_text('def register(registry):\n registry.add_route("partial",lambda v,q:{"bad":True})\n raise RuntimeError("synthetic registration failure")\n')
        env={"PYTHONPATH":os.pathsep.join([str(root),str(reference.resolve())]),"MONEYHUB_TODAY":"2030-06-15"}
        with mock.patch.dict(os.environ,env):
            factory=native_factory(reference.resolve(),binary.resolve(),make_server)
            for enabled in (True,False):
                cfg=Config(bank_db=bank,data_dir=root/("enabled" if enabled else "disabled"),no_auth=True,pin=None,bind="127.0.0.1",port=0,plugins="mhp_native_good,mhp_native_broken" if enabled else "")
                with mock.patch.dict(os.environ,{} if enabled else {"MONEYHUB_PLUGIN_PYTHON":"/nonexistent-python"}):srv=factory(cfg)
                def request(path):
                    conn=http.client.HTTPConnection(*srv.server_address,timeout=10);conn.request("GET",path);reply=conn.getresponse();data=json.loads(reply.read());status=reply.status;conn.close();return status,data
                try:
                    status,description=request("/api/plugins")
                    if enabled:
                        records.append({"case":"transactional_registration","ok":status==200 and description["loaded"]==["mhp_native_good"] and description["routes"]==["probe"] and description["commands"]==["plug-report"] and description["parsers"]==["plugin-document"] and len(description["errors"])==1})
                        status,first=request("/api/plugins/probe?value=synthetic");_,second=request("/api/plugins/probe")
                        records.append({"case":"native_snapshot_and_persistent_host","ok":status==200 and first["calls"]==1 and second["calls"]==2 and first["native_core"] and first["year"]==2030 and first["has_taxonomy"] and first["transactions"]>0 and first["query"]=={"value":"synthetic"}})
                        records.append({"case":"failed_registration_is_atomic","ok":request("/api/plugins/partial")[0]==404})
                    else:records.append({"case":"no_python_needed_without_plugins","ok":status==200 and description=={"loaded":[],"commands":[],"routes":[],"parsers":[],"bill_templates":[],"errors":[]}})
                finally:srv.shutdown();srv.server_close();srv.app.hub.close()
            command_env={k:v for k,v in os.environ.items() if not k.startswith("MONEYHUB_")}|{"MONEYHUB_DATA_DIR":str(root/"command"),"MONEYHUB_PLUGINS":"mhp_native_good"}
            completed=subprocess.run([str(binary.resolve()),"plug-report","--custom","value"],env=command_env,text=True,capture_output=True,timeout=15)
            records.append({"case":"plugin_command_passthrough","ok":completed.returncode==7 and completed.stdout=="plugin command --custom|value\n"})
    return {"cases":records,"diffs":sum(not r["ok"] for r in records)}
if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--reference",type=Path,required=True);p.add_argument("--rust",type=Path,required=True);p.add_argument("--out",type=Path,required=True);a=p.parse_args();result=run(a.reference,a.rust);a.out.write_text(json.dumps(result,indent=2)+"\n");print(json.dumps(result));raise SystemExit(bool(result["diffs"]))
