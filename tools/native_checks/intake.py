from __future__ import annotations
import argparse
import base64
from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import sys
import unittest


def run(reference: Path, pure: Path, parsers_only=False, ocr_only=False, pipeline_only=False, binary:Path|None=None):
    pure=pure.resolve()
    binary=binary.resolve() if binary else None
    sys.path.insert(0, str(reference.resolve()))
    sys.modules.pop("tests", None)
    from moneyhub_oss.intake import catalog, ocr, parsers, receipt_text, bills, pipeline
    from moneyhub_oss.intake.orders import base as order_base
    from tests import test_intake, test_intake_ocr, test_orders, test_orders_load
    original = catalog.Catalog
    def call(operation, root, values, limits, conn=None, env=None):
        db = conn.execute("PRAGMA database_list").fetchone()[2] if conn is not None else ""
        if conn is not None: conn.commit()
        done = subprocess.run([str(pure.resolve())], input=json.dumps({"fn":"intake", "args":[operation,str(root),values,asdict(limits),db]})+"\n", text=True,capture_output=True,timeout=40,env=env)
        if done.returncode: raise RuntimeError(done.stderr[-500:])
        reply = json.loads(done.stdout)
        if "error" in reply: raise RuntimeError(reply["error"])
        result = reply["ok"]
        if "exception" in result:
            cls = getattr(catalog,result["exception"],None) or getattr(ocr,result["exception"],None) or getattr(parsers,result["exception"],RuntimeError)
            raise cls(result["message"])
        return result["value"]
    def content(source):
        return base64.b64encode(bytes(source) if isinstance(source,(bytes,bytearray,memoryview)) else Path(source).read_bytes()).decode()
    class NativeCatalog(original):
        def add(self,source,original_name,parent_sha=None):
            return call("add",self.root.parent,{"base64":content(source),"name":original_name,"parent_sha":parent_sha},self.limits,self.conn)
        def get(self,sha):return Path(call("get",self.root.parent,{"sha":sha},self.limits,self.conn))
        def entry(self,sha):return call("entry",self.root.parent,{"sha":sha},self.limits,self.conn)
        def record(self,sha,**kw):return call("record",self.root.parent,{"sha":sha,**kw},self.limits,self.conn)
        def extract_entries(self,sha,limits=None):return extract_entries(self.get(sha),self.extracted/sha,limits or self.limits)
        def extract(self,sha,limits=None):return [sha for sha,_ in self.extract_entries(sha,limits)]
    def extract_entries(source,dest,limits=None):return call("extract",dest,{"base64":content(source)},limits or catalog.Limits())
    catalog.Catalog=NativeCatalog
    catalog.extract_zip_entries=extract_entries
    catalog.extract_zip=lambda source,dest,limits=None:[sha for sha,_ in extract_entries(source,dest,limits)]
    ocr.read_pdf_text=lambda path,max_pages=None:call("pdf","",{"base64":content(path)},catalog.Limits(max_pdf_pages=500 if max_pages is None else max_pages))
    suite=unittest.TestSuite()
    if not parsers_only and not ocr_only and not pipeline_only:
        for cls in [test_intake.CatalogCase,test_intake_ocr.PdfCase]:suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(cls))
    class ArchiveFormats(unittest.TestCase):
        def test_python_compression_formats_cross_native_reader(self):
            import tempfile,zipfile
            with tempfile.TemporaryDirectory() as tmp:
                for method in [zipfile.ZIP_STORED,zipfile.ZIP_DEFLATED,zipfile.ZIP_BZIP2,zipfile.ZIP_LZMA]:
                    data=test_intake.make_zip([("file.csv",b"alpha beta")],method)
                    result=extract_entries(data,Path(tmp)/str(method))
                    self.assertEqual((Path(tmp)/str(method)/result[0][0]).read_bytes(),b"alpha beta")
    if pipeline_only:
        if binary:
            from moneyhub_oss import cli
            def native_cli(argv):
                done=subprocess.run([str(binary),*argv],text=True,capture_output=True,timeout=40)
                print(done.stdout,end="");print(done.stderr,end="",file=sys.stderr)
                return done.returncode
            cli.main=native_cli
        from moneyhub_oss.intake.orders import load
        def cfg_values(hub,options):
            return {"bank_db":str(hub.cfg.bank_db),"plugins":hub.cfg.plugins,"intake_max_mb":hub.cfg.intake_max_mb,"grammar":getattr(hub.cfg,"receipt_grammar",None),**{k:v for k,v in options.items() if k!="ocr_backend"}}
        def ingest(hub,path,*,name=None,**options):
            raw=bytes(path) if isinstance(path,(bytes,bytearray,memoryview)) else Path(path).read_bytes()
            name=name or (None if isinstance(path,(bytes,bytearray,memoryview)) else Path(path).name)
            if not name:raise catalog.IntakeError("intake: a byte source needs a name")
            cat=catalog.Catalog(hub.cfg.data_dir,hub.hub,catalog.Limits.from_config(hub.cfg));cat.add(raw,name)
            return call("ingest",hub.cfg.data_dir,{"base64":content(raw),"name":name,**cfg_values(hub,options)},cat.limits,hub.hub)
        pipeline.ingest=ingest
        pipeline.retry=lambda hub,sha,**options:call("retry",hub.cfg.data_dir,{"sha":sha,**cfg_values(hub,options)},catalog.Limits.from_config(hub.cfg),hub.hub)
        def load_orders(hub,result,sha):
            value=call("load_orders",hub.cfg.data_dir,{"result":asdict(result),"sha":sha,**cfg_values(hub,{})},catalog.Limits(),hub.hub)
            hub._bump();return value
        load.load_orders=load_orders
        for cls in [test_orders_load.Loaded,test_orders_load.Matching,test_orders_load.Splits]:suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(cls))
        if binary:suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(test_orders_load.Ingest))
        for name in unittest.defaultTestLoader.getTestCaseNames(test_intake.IngestCase):
            if binary or "cli" not in name and name!="test_the_ofx_org_names_the_bank_when_no_flag_is_given":suite.addTest(test_intake.IngestCase(name))
        for name in unittest.defaultTestLoader.getTestCaseNames(test_intake_ocr.DegradeCase):
            if binary or "cli" not in name:suite.addTest(test_intake_ocr.DegradeCase(name))
    elif ocr_only:
        class NativeBackend:
            def __init__(self,binary="tesseract",timeout=30,max_output=ocr.MAX_OUTPUT,env=None):
                self.binary,self.timeout,self.max_output,self.env=binary,timeout,max_output,env
            def ask(self,operation,path=""):
                return call("ocr","",{"operation":operation,"path":str(path),"binary":self.binary,"timeout":self.timeout,"max_output":self.max_output},catalog.Limits(),env=self.env)
            def available(self):return self.ask("available")
            def text(self,path):return self.ask("text",path)
        ocr.TesseractBackend=NativeBackend
        suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(test_intake_ocr.BackendCase))
    elif not parsers_only:suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(ArchiveFormats))
    else:
        def order_parse(parser,path):
            try:raw=content(path)
            except OSError as e:raise parsers.ParserError(f"orders: cannot read the file: {e.strerror}")
            result=call("orders","",{"base64":raw,"path":str(path),"parser":parser.name},catalog.Limits(max_bytes=parser.max_bytes))
            return parsers.ParseResult(**result)
        def order_detect(parser,path):
            try:raw=content(path)
            except OSError:return 0.0
            return call("order_detect","",{"base64":raw,"path":str(path),"parser":parser.name},catalog.Limits())
        order_base.OrderParser.parse=order_parse
        order_base.OrderParser.detect=order_detect
        receipt_text.ReceiptTextParser.parse_text=lambda parser,text:call("receipt","",{"text":text,"grammar":parser.grammar},catalog.Limits())
        bills.GenericBillTemplate.parse=lambda template,text:call("bill","",{"text":text},catalog.Limits())
        for cls in [test_orders.AmazonCase,test_orders.AppleCase,test_orders.EbayCase,test_orders.WalmartCase,test_intake_ocr.ReceiptCase,test_intake_ocr.BillsCase]:
            suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(cls))
        class ReceiptMoney(test_intake_ocr.ReceiptCase):
            def test_receipt_amounts_tax_discounts_and_dates_reconcile(self):
                parser = receipt_text.ReceiptTextParser(ocr_backend=ocr.NullBackend())
                taxes = [8675,204,140,10592,140,120,156,80,56,88,70,820]
                self.assertEqual(len(test_intake_ocr.VARIED), 12)
                for index, (text, store, day, total) in enumerate(test_intake_ocr.VARIED):
                    with self.subTest(index=index):
                        doc = parser.parse_text(text)
                        self.assertEqual((doc['store'], doc['date'], doc['total_cents'], doc['tax_cents']), (store, day, total, taxes[index]))
                        net = sum(item['amount_cents'] - item['discount_cents'] for item in doc['items'])
                        self.assertEqual(net + doc['tax_cents'], total)
            def test_a_product_named_total_is_still_an_item(self):
                doc = receipt_text.ReceiptTextParser().parse_text('CEREAL MART\nDATE 2030-06-15\n----------------\nTOTAL CEREAL 4.25\nSUBTOTAL 4.25\nTAX 0.25\nAMOUNT DUE 4.50')
                self.assertEqual((doc['total_cents'], doc['tax_cents']), (450, 25))
                self.assertEqual([(item['description'], item['amount_cents']) for item in doc['items']], [('TOTAL CEREAL', 425)])
            def test_invalid_calendar_date_is_not_shown_as_a_real_date(self):
                doc = receipt_text.ReceiptTextParser().parse_text('CAFE\nDATE 2030-02-31\n-----\nCOFFEE 4.25\nTOTAL 4.25')
                self.assertIsNone(doc['date'])
        suite.addTest(ReceiptMoney('test_receipt_amounts_tax_discounts_and_dates_reconcile'))
        suite.addTest(ReceiptMoney('test_invalid_calendar_date_is_not_shown_as_a_real_date'))
        suite.addTest(ReceiptMoney('test_a_product_named_total_is_still_an_item'))
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    return {"tests":result.testsRun,"failures":len(result.failures),"errors":len(result.errors),"failed_ids":[t.id() for t,_ in result.failures+result.errors]}
if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--reference",type=Path,required=True);p.add_argument("--pure",type=Path,required=True);p.add_argument("--out",type=Path,required=True);p.add_argument("--parsers",action="store_true");p.add_argument("--ocr",action="store_true");p.add_argument("--pipeline",action="store_true");p.add_argument("--rust",type=Path);a=p.parse_args();result=run(a.reference,a.pure,a.parsers,a.ocr,a.pipeline,a.rust);a.out.write_text(json.dumps(result,indent=2)+"\n");raise SystemExit(bool(result["failures"]+result["errors"]))
