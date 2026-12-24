use crate::{http::Out, hub::Hub, identity::AccessContext};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FeedbackTarget {
    Transaction,
    Rule,
    Merchant,
    Series,
    Bill,
    Item,
    Receipt,
    Statement,
    Folder,
}

#[derive(Clone, Copy, Debug)]
pub struct FeedbackOperation {
    pub target: FeedbackTarget,
    pub action: &'static str,
}

#[derive(Clone, Copy, Debug)]
pub enum CheckOperation {
    Merchant,
    Series,
    Bill,
    Receipt,
}

#[derive(Clone, Copy, Debug)]
pub enum Operation {
    FinancialRead,
    FinancialWrite,
    Security,
    SessionRead,
    AgentAdmin,
    Connections,
    SavedViewRead,
    SavedViewChange,
    ReceiptRead,
    ReceiptChange,
    ReceiptUpload,
    Logo,
    AgentProtocol,
    Tool(platform::tools::Operation),
    Feedback(FeedbackOperation),
    Check(CheckOperation),
    Undo(FeedbackOperation),
    Plugin(platform::plugins::RoutePermission),
}

#[derive(Clone, Copy, Debug)]
pub enum Channel {
    Browser,
    Agent(Option<platform::tools::Operation>),
    Receipt,
}

pub struct Access {
    pub actor: AccessContext,
    pub channel: Channel,
}

impl Access {
    pub fn authority(&self) -> &'static str {
        match self.channel {
            Channel::Browser => "browser",
            Channel::Agent(_) => "agent",
            Channel::Receipt => "receipt",
        }
    }

    pub fn require(&self, hub: &Hub, operation: Operation) -> Result<(), views::Fail> {
        self.check(hub, Some(operation))
            .map_err(|out| views::err(out.status, "operation is not permitted"))
    }

    pub fn check(&self, hub: &Hub, operation: Option<Operation>) -> Result<(), Out> {
        if hub.identity.ready(&hub.hub).ok().as_ref() != Some(&self.actor) {
            return Err(Out::error(401, "sign in"));
        }
        let allowed = match (self.channel, operation) {
            (
                Channel::Browser,
                Some(
                    Operation::FinancialRead
                    | Operation::FinancialWrite
                    | Operation::Security
                    | Operation::SessionRead
                    | Operation::AgentAdmin
                    | Operation::Connections
                    | Operation::SavedViewRead
                    | Operation::SavedViewChange
                    | Operation::ReceiptRead
                    | Operation::ReceiptChange
                    | Operation::ReceiptUpload
                    | Operation::Logo
                    | Operation::Feedback(_)
                    | Operation::Plugin(platform::plugins::RoutePermission::OwnerFinancialRead),
                ),
            ) => true,
            (Channel::Browser, Some(Operation::Check(CheckOperation::Merchant | CheckOperation::Series
                | CheckOperation::Bill | CheckOperation::Receipt))) => true,
            (Channel::Browser, Some(Operation::Undo(operation))) => matches!(operation.target,
                FeedbackTarget::Transaction | FeedbackTarget::Rule | FeedbackTarget::Merchant
                | FeedbackTarget::Series | FeedbackTarget::Bill | FeedbackTarget::Item
                | FeedbackTarget::Receipt | FeedbackTarget::Statement | FeedbackTarget::Folder),
            (Channel::Agent(_), Some(Operation::AgentProtocol)) => true,
            (Channel::Agent(Some(granted)), Some(Operation::Tool(requested))) => {
                granted == requested
            }
            (Channel::Agent(Some(tool)), Some(Operation::Feedback(feedback))) => {
                use platform::tools::Operation as Tool;
                matches!(
                    (tool, feedback.target, feedback.action),
                    (Tool::AddNote, FeedbackTarget::Transaction, "note")
                        | (
                            Tool::CategorizeTransaction,
                            FeedbackTarget::Transaction,
                            "category"
                        )
                        | (Tool::AddRule, FeedbackTarget::Rule, "create")
                )
            }
            (Channel::Receipt, Some(Operation::ReceiptUpload)) => true,
            _ => false,
        };
        if allowed {
            Ok(())
        } else {
            Err(Out::error(403, "operation is not permitted"))
        }
    }
}

type Handler<'a> = Box<dyn FnOnce(&mut Hub, &Access) -> Out + 'a>;

pub struct Protected<'a> {
    operation: Option<Operation>,
    handler: Handler<'a>,
}

impl<'a> Protected<'a> {
    pub fn new(
        operation: Option<Operation>,
        handler: impl FnOnce(&mut Hub, &Access) -> Out + 'a,
    ) -> Self {
        Self {
            operation,
            handler: Box::new(handler),
        }
    }

    pub fn run(self, hub: &mut Hub, access: &Access) -> Out {
        if let Err(out) = access.check(hub, self.operation) {
            return out;
        }
        (self.handler)(hub, access)
    }

    /// `run`, but a save that is sent again with the same key is answered from the first one.
    pub fn run_once(self, hub: &mut Hub, access: &Access, key: &str, asked: &str) -> Out {
        if let Err(out) = access.check(hub, self.operation) {
            return out;
        }
        crate::writes::transaction::once(hub, &access.actor.actor_id, key, asked, |hub| (self.handler)(hub, access))
    }
}
