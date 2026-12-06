//! Each session can leave connection-wide runtime discovery independently.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use crate::resolver::{
    ResolverControl, ResolverControlOutcome, ResolverStopHandle, ResolverTerminalReport,
};
use tokio::sync::watch;

use super::startup::Discovered;

pub(super) struct Discovery {
    pub(super) result: watch::Sender<Option<Result<Arc<Discovered>, String>>>,
    pub(super) owner_settled: watch::Sender<bool>,
    state: Mutex<State>,
}

#[derive(Default)]
struct State {
    subscribers: usize,
    stopping: bool,
    resolver: Option<ResolverStopHandle>,
}

pub(super) struct Subscription {
    discovery: Arc<Discovery>,
    default: bool,
    attached: AtomicBool,
    detached: watch::Sender<Option<ResolverControlOutcome>>,
}

impl Discovery {
    pub(super) fn new() -> Arc<Self> {
        Arc::new(Self {
            result: watch::channel(None).0,
            owner_settled: watch::channel(false).0,
            state: Mutex::default(),
        })
    }

    pub(super) fn subscribe(self: &Arc<Self>, default: bool) -> Subscription {
        self.state.lock().expect("discovery lock").subscribers += 1;
        Subscription {
            discovery: self.clone(),
            default,
            attached: AtomicBool::new(true),
            detached: watch::channel(None).0,
        }
    }

    pub(super) fn register(&self, resolver: ResolverStopHandle) -> Result<(), String> {
        let mut state = self.state.lock().expect("discovery lock");
        if state.stopping {
            return Err("worker startup interrupted".into());
        }
        state.resolver = Some(resolver);
        Ok(())
    }

    pub(super) fn cancel(&self) -> Result<(), String> {
        let resolver = {
            let mut state = self.state.lock().expect("discovery lock");
            state.stopping = true;
            state.resolver.clone()
        };
        resolver.map_or(Ok(()), |resolver| resolver.stop())
    }
}

impl Subscription {
    pub(super) fn detached(&self) -> watch::Receiver<Option<ResolverControlOutcome>> {
        self.detached.subscribe()
    }

    fn leave(&self, outcome: ResolverControlOutcome) -> Result<bool, String> {
        if !self.attached.swap(false, Ordering::AcqRel) {
            return Ok(false);
        }
        let resolver = {
            let mut state = self.discovery.state.lock().expect("discovery lock");
            state.subscribers -= 1;
            if state.subscribers > 0 {
                self.detached.send_replace(Some(outcome));
                return Ok(true);
            }
            state.stopping = true;
            state.resolver.clone()
        };
        match (resolver, outcome) {
            (Some(resolver), ResolverControlOutcome::Interrupted) => resolver.interrupt(),
            (Some(resolver), ResolverControlOutcome::Cancelled) => resolver.stop().map(|()| true),
            (None, _) => Ok(true),
        }
    }
}

impl ResolverControl for Subscription {
    fn stop(&self) -> Result<(), String> {
        self.leave(ResolverControlOutcome::Cancelled).map(|_| ())
    }
    fn interrupt(&self) -> Result<bool, String> {
        self.leave(ResolverControlOutcome::Interrupted)
    }
    fn phase(&self) -> Option<&'static str> {
        if self.cleanup_confirmed() {
            return None;
        }
        if self.default
            && let Some(resolver) = &self
                .discovery
                .state
                .lock()
                .expect("discovery lock")
                .resolver
        {
            return resolver.phase_observation().phase();
        }
        Some("startup")
    }
    fn control_outcome(&self) -> Option<ResolverControlOutcome> {
        *self.detached.borrow()
    }
    fn cleanup_confirmed(&self) -> bool {
        self.detached.borrow().is_some() || self.discovery.result.borrow().is_some()
    }
    fn retirement_confirmed(&self) -> bool {
        self.cleanup_confirmed()
    }
    fn terminal_report(&self) -> Option<ResolverTerminalReport> {
        None
    }
}

impl Drop for Subscription {
    fn drop(&mut self) {
        if *self.attached.get_mut() {
            self.discovery
                .state
                .lock()
                .expect("discovery lock")
                .subscribers -= 1;
        }
    }
}
