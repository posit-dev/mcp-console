//! Session controls for one shared resolver. Only its last subscriber may stop it.

use super::{ResolverControl, ResolverControlOutcome, ResolverStopHandle, ResolverTerminalReport};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use tokio::sync::watch;

#[derive(Default)]
pub(crate) struct Subscriptions {
    state: Mutex<State>,
}

#[derive(Default)]
struct State {
    subscribers: usize,
    stopping: Option<ResolverControlOutcome>,
    resolver: Option<ResolverStopHandle>,
    finished: bool,
}

pub(crate) struct Subscription {
    group: Arc<Subscriptions>,
    default: bool,
    attached: AtomicBool,
    detached: watch::Sender<Option<ResolverControlOutcome>>,
}

impl Subscriptions {
    pub(crate) fn subscribe(self: &Arc<Self>, default: bool) -> Subscription {
        self.state
            .lock()
            .expect("resolver subscription lock")
            .subscribers += 1;
        Subscription {
            group: self.clone(),
            default,
            attached: AtomicBool::new(true),
            detached: watch::channel(None).0,
        }
    }

    pub(crate) fn register(
        &self,
        resolver: ResolverStopHandle,
    ) -> Result<(), ResolverControlOutcome> {
        let mut state = self.state.lock().expect("resolver subscription lock");
        if let Some(outcome) = state.stopping {
            return Err(outcome);
        }
        state.resolver = Some(resolver);
        Ok(())
    }

    pub(crate) fn finish(&self, publish: impl FnOnce()) {
        let mut state = self.state.lock().expect("resolver subscription lock");
        state.finished = true;
        publish();
    }

    pub(crate) fn cancel(&self) -> Result<(), String> {
        let resolver = {
            let mut state = self.state.lock().expect("resolver subscription lock");
            state.stopping = Some(ResolverControlOutcome::Cancelled);
            state.resolver.clone()
        };
        resolver.map_or(Ok(()), |resolver| resolver.stop())
    }
}

impl Subscription {
    pub(crate) fn detached(&self) -> watch::Receiver<Option<ResolverControlOutcome>> {
        self.detached.subscribe()
    }

    fn leave(&self, outcome: ResolverControlOutcome) -> Result<bool, String> {
        if !self.attached.swap(false, Ordering::AcqRel) {
            return Ok(false);
        }
        let resolver = {
            let mut state = self.group.state.lock().expect("resolver subscription lock");
            state.subscribers -= 1;
            if state.finished {
                return Ok(false);
            }
            if state.subscribers > 0 {
                self.detached.send_replace(Some(outcome));
                return Ok(true);
            }
            state.stopping = Some(outcome);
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
                .group
                .state
                .lock()
                .expect("resolver subscription lock")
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
        self.detached.borrow().is_some()
            || self
                .group
                .state
                .lock()
                .expect("resolver subscription lock")
                .finished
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
            self.group
                .state
                .lock()
                .expect("resolver subscription lock")
                .subscribers -= 1;
        }
    }
}
