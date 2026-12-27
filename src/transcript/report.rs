//! Incremental report projection. Result text is spooled by observed interval,
//! so later polls join their cells without retaining response history in memory.
use super::event::{Envelope, Event, Outcome, RecordedContent};
use super::{Interval, Owner, ResultOrigin};
use std::collections::{BTreeMap, BTreeSet};
use std::io::{Read as _, Seek as _, SeekFrom, Write as _};
use std::sync::{Arc, Mutex};

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum SectionId {
    Startup,
    Cell(u64),
    Post(u64),
    Submission(u64),
    Notices(u64),
    Note(u64),
}
impl SectionId {
    fn owner(owner: Owner) -> Self {
        match owner.interval {
            Interval::Startup => Self::Startup,
            Interval::Cell => Self::Cell(owner.cell_id.expect("cell identity")),
            Interval::Post => Self::Post(owner.cell_id.expect("post identity")),
        }
    }
    fn heading(self) -> String {
        match self {
            Self::Startup => "Startup output".into(),
            Self::Cell(id) => format!("Cell {id:03}"),
            Self::Post(id) => format!("Between cells (after {id:03})"),
            // Immediate evaluations can execute without a numbered cell.
            Self::Submission(_) => "Submission".into(),
            Self::Notices(_) => "Response notices".into(),
            Self::Note(_) => "Journal note".into(),
        }
    }
}
struct Section {
    spool: Arc<Mutex<std::fs::File>>,
    ranges: Vec<(u64, u64)>,
    sequence: u64,
    source_call: Option<u64>,
    completion: Option<bool>,
}
impl Section {
    fn new(sequence: u64, spool: Arc<Mutex<std::fs::File>>) -> Self {
        Self {
            spool,
            ranges: Vec::new(),
            sequence,
            source_call: None,
            completion: None,
        }
    }
    fn append(&mut self, bytes: &[u8]) -> Result<(), String> {
        let mut spool = self
            .spool
            .lock()
            .map_err(|_| "report spool lock poisoned")?;
        let offset = spool.seek(SeekFrom::End(0)).map_err(|e| e.to_string())?;
        spool.write_all(bytes).map_err(|e| e.to_string())?;
        if let Some((previous, length)) = self.ranges.last_mut()
            && *previous + *length == offset
        {
            *length += bytes.len() as u64;
        } else {
            self.ranges.push((offset, bytes.len() as u64));
        }
        Ok(())
    }
    fn fence(&mut self, language: &str, text: &str) -> Result<(), String> {
        let mut fragment = String::new();
        super::markdown::push_fence(&mut fragment, language, text);
        self.append(fragment.as_bytes())
    }
}
struct Pending {
    section: Option<Section>,
    target: Option<(u64, SectionId)>,
    result: bool,
}
struct PublishedSection {
    start: u64,
    content_end: u64,
    // Last spool range and the bytes already copied from it. A later
    // append can extend that range or start another after a different cell.
    resume: (usize, u64),
}
struct Published {
    file: std::fs::File,
    sections: BTreeMap<(u64, SectionId), PublishedSection>,
    end: u64,
}
pub(super) struct Reports {
    spool: Arc<Mutex<std::fs::File>>,
    pending: BTreeMap<u64, Pending>,
    sections: BTreeMap<(u64, SectionId), Section>,
    order: BTreeSet<(u64, u64, SectionId)>,
    dirty: BTreeSet<(u64, u64, SectionId)>,
    active: BTreeMap<u64, Option<Published>>,
    call_workers: BTreeMap<u64, u64>,
    pending_notes: BTreeMap<String, BTreeMap<u64, Section>>,
}
impl Reports {
    pub(super) fn new() -> Result<Self, String> {
        // Keep one anonymous handle throughout projection. Never reopen a
        // temporary path that submitted code might replace with a host symlink.
        Ok(Self {
            spool: Arc::new(Mutex::new(tempfile::tempfile().map_err(|e| e.to_string())?)),
            pending: BTreeMap::new(),
            sections: BTreeMap::new(),
            order: BTreeSet::new(),
            dirty: BTreeSet::new(),
            active: BTreeMap::new(),
            call_workers: BTreeMap::new(),
            pending_notes: BTreeMap::new(),
        })
    }

    fn section(&mut self, session: u64, id: SectionId, sequence: u64) -> &mut Section {
        if !self.sections.contains_key(&(session, id)) {
            self.insert_section(session, id, Section::new(sequence, self.spool.clone()));
        }
        let section = self.sections.get_mut(&(session, id)).unwrap();
        self.dirty.insert((session, section.sequence, id));
        section
    }
    fn insert_section(&mut self, session: u64, id: SectionId, section: Section) {
        self.order.insert((session, section.sequence, id));
        self.dirty.insert((session, section.sequence, id));
        self.sections.insert((session, id), section);
    }
    fn remove_section(&mut self, session: u64, id: SectionId) -> Option<Section> {
        let section = self.sections.remove(&(session, id))?;
        self.order.remove(&(session, section.sequence, id));
        self.dirty.insert((session, section.sequence, id));
        Some(section)
    }
    fn submission(&self, owner: Option<Owner>, call_id: u64) -> Option<(u64, SectionId)> {
        if let Some(pending) = self.pending.get(&call_id) {
            return pending.target;
        }
        let session = owner?.session_id;
        let key = (session, SectionId::Submission(call_id));
        if self.sections.contains_key(&key) {
            return Some(key);
        }
        // Cell entry can overtake the assembly of a pre-entry observation.
        // The promoted section retains its source identity across that race.
        self.sections
            .range((session, SectionId::Cell(0))..=(session, SectionId::Cell(u64::MAX)))
            .rev()
            .find_map(|(key, section)| (section.source_call == Some(call_id)).then_some(*key))
    }
    pub(super) fn discard_source(&mut self, call_id: u64) {
        self.pending.remove(&call_id);
    }
    pub(super) fn retire_worker(&mut self, session: u64) {
        self.active.remove(&session);
    }
    pub(super) fn worker_notice(
        &mut self,
        session: u64,
        call_id: u64,
        sequence: u64,
        text: &str,
    ) -> Result<(), String> {
        self.section(session, SectionId::Notices(call_id), sequence)
            .fence("text", text)
    }
    pub(super) fn observe(
        &mut self,
        envelope: &Envelope<'_>,
        addressed: Option<u64>,
    ) -> Result<Vec<u64>, String> {
        let sequence = envelope.sequence;
        let mut changed = Vec::new();
        match &envelope.event {
            Event::WorkerStarted {
                session,
                session_id,
                ..
            } => {
                self.active.insert(*session_id, None);
                // Startup output precedes the first cell even when its source
                // was submitted before acquisition.
                self.section(*session_id, SectionId::Startup, 0);
                if let Some(notes) = self.pending_notes.remove(*session) {
                    for (call_id, section) in notes {
                        self.insert_section(*session_id, SectionId::Note(call_id), section);
                    }
                    changed.push(*session_id);
                }
            }
            Event::ToolCall {
                call_id,
                session,
                request,
                ..
            } => {
                let mut section = None;
                let mut has_source = false;
                if let Some(arguments) = &request.arguments {
                    if let Some(note) = arguments.get("note").and_then(serde_json::Value::as_str) {
                        let mut entry = Section::new(sequence, self.spool.clone());
                        let mut fragment = String::new();
                        super::markdown::push_note(&mut fragment, note);
                        entry.append(fragment.as_bytes())?;
                        section = Some(entry);
                    }
                    for language in ["r", "python", "sql"] {
                        if let Some(source) =
                            arguments.get(language).and_then(serde_json::Value::as_str)
                        {
                            has_source = true;
                            if section.is_none() {
                                section = Some(Section::new(sequence, self.spool.clone()));
                            }
                            section.as_mut().unwrap().fence(language, source)?;
                        }
                    }
                }
                if has_source {
                    self.pending.insert(
                        *call_id,
                        Pending {
                            section,
                            target: None,
                            result: false,
                        },
                    );
                } else if let Some(worker) = addressed {
                    self.call_workers.insert(*call_id, worker);
                    if let Some(section) = section {
                        self.insert_section(worker, SectionId::Note(*call_id), section);
                        changed.push(worker);
                    }
                } else if let Some(section) = section {
                    self.pending_notes
                        .entry((*session).to_owned())
                        .or_default()
                        .insert(*call_id, section);
                }
            }
            Event::SourceAssociated {
                call_id,
                session_id,
            } => {
                if let Some(pending) = self.pending.get_mut(call_id) {
                    let key = (*session_id, SectionId::Submission(*call_id));
                    pending.target = Some(key);
                    let result = pending.result;
                    if let Some(section) = pending.section.take() {
                        self.insert_section(key.0, key.1, section);
                    }
                    if result {
                        self.pending.remove(call_id);
                    }
                    changed.push(*session_id);
                }
            }
            Event::CellStarted { call_id, owner } => {
                let key = (owner.session_id, SectionId::owner(*owner));
                if let Some(pending) = self.pending.get_mut(call_id) {
                    pending.target = Some(key);
                }
                // Retirement can settle both admission and the initial reply
                // before cell entry. The worker's submission still owns the
                // source, its position among notes and any earlier preview.
                if let Some(section) = self.remove_section(key.0, SectionId::Submission(*call_id)) {
                    self.insert_section(key.0, key.1, section);
                }
                self.section(key.0, key.1, sequence).source_call = Some(*call_id);
                changed.push(owner.session_id);
            }
            Event::CellEnded {
                owner,
                completion_confirmed,
                ..
            } => {
                self.section(owner.session_id, SectionId::owner(*owner), sequence)
                    .completion = Some(*completion_confirmed);
                changed.push(owner.session_id);
                self.section(
                    owner.session_id,
                    SectionId::Post(owner.cell_id.expect("cell identity")),
                    sequence,
                );
            }
            Event::SourceFinished { call_id } => {
                if self
                    .pending
                    .get(call_id)
                    .is_some_and(|p| p.target.is_none())
                {
                    self.pending.remove(call_id);
                }
            }
            Event::ToolResult {
                call_id,
                parts,
                outcome,
                ..
            } => {
                // Validation errors may bypass the output tape entirely.
                // Use the addressed worker for errors without a submission
                // whether or not the result has recorded output ranges.
                let addressed = self.call_workers.remove(call_id);
                let is_error = match outcome {
                    Outcome::Error { .. } => true,
                    Outcome::Result { result } => result.is_error == Some(true),
                };
                let target = self
                    .pending
                    .get(call_id)
                    .and_then(|p| p.target)
                    .or_else(|| {
                        addressed
                            .filter(|_| is_error)
                            .map(|id| (id, SectionId::Notices(*call_id)))
                    });
                match outcome {
                    Outcome::Error { error } => {
                        if let Some((session, id)) = target {
                            self.section(session, id, sequence)
                                .fence("text", &error.message)?;
                            changed.push(session);
                        } else if let Some(section) = self
                            .pending
                            .get_mut(call_id)
                            .and_then(|p| p.section.as_mut())
                        {
                            section.fence("text", &error.message)?;
                        }
                    }
                    Outcome::Result { result } => {
                        for (index, block) in result.content.iter().enumerate() {
                            if matches!(block, RecordedContent::Text(text) if text.meta.as_ref().is_some_and(|meta| meta.get(super::BUNDLE_META) == Some(&serde_json::Value::Bool(true))))
                            {
                                continue;
                            }
                            // Direct replies outside the tape can have no ranges.
                            let ranges: Vec<_> =
                                parts.iter().filter(|part| part.block == index).collect();
                            if ranges.is_empty()
                                && let RecordedContent::Text(text) = block
                            {
                                if let Some((session, id)) = target {
                                    self.section(session, id, sequence)
                                        .fence("text", &text.text)?;
                                    changed.push(session);
                                } else if let Some(section) = self
                                    .pending
                                    .get_mut(call_id)
                                    .and_then(|p| p.section.as_mut())
                                {
                                    section.fence("text", &text.text)?;
                                }
                            }
                            for part in ranges {
                                let mut source_call = *call_id;
                                let key = match part.fragment.origin() {
                                    ResultOrigin::Connection | ResultOrigin::PrivatePath => {
                                        continue;
                                    }
                                    ResultOrigin::Call => target,
                                    ResultOrigin::WorkerNotice(owner) => {
                                        Some((owner.session_id, SectionId::Notices(*call_id)))
                                    }
                                    ResultOrigin::Interval(owner) => {
                                        if owner.omit_from_projections {
                                            continue;
                                        }
                                        Some((owner.session_id, SectionId::owner(owner)))
                                    }
                                    ResultOrigin::Submission { owner, call_id } => {
                                        if owner.is_some_and(|owner| owner.omit_from_projections) {
                                            continue;
                                        }
                                        source_call = call_id;
                                        self.submission(owner, call_id)
                                    }
                                };
                                let section = if let Some((session, id)) = key {
                                    changed.push(session);
                                    self.section(session, id, sequence)
                                } else if let Some(section) = self
                                    .pending
                                    .get_mut(&source_call)
                                    .and_then(|p| p.section.as_mut())
                                {
                                    // A running reply can precede worker acquisition.
                                    // Keep its preview with the still-unbound source.
                                    section
                                } else {
                                    continue;
                                };
                                if matches!(part.fragment, super::ResultFragment::OmissionAt(_)) {
                                    section.append(b"_Output omitted here. Totals apply to the combined response in the connection transcript._\n\n")?;
                                    if part.start == part.end {
                                        continue;
                                    }
                                }
                                match block {
                                    RecordedContent::Text(text) => section.fence(
                                        "text",
                                        text.text
                                            .get(part.start..part.end)
                                            .ok_or("report text range unavailable")?,
                                    )?,
                                    RecordedContent::Image {
                                        artifact_id,
                                        retained,
                                        mime_type,
                                        ..
                                    } => {
                                        if *retained != Some(false)
                                            && let Some(id) = artifact_id
                                        {
                                            section.append(
                                                format!(
                                                    "![Recorded image](<images/{}>)\n\n",
                                                    super::bundle::image_name(*id, mime_type)
                                                )
                                                .as_bytes(),
                                            )?;
                                        } else {
                                            section.fence("text", "[Recorded image unavailable: capture did not retain this image.]")?;
                                        }
                                    }
                                    RecordedContent::Other(_) => {}
                                }
                            }
                        }
                    }
                }
                // Association and the first reply can arrive in either order.
                // Only the source owner can discard an unassigned submission.
                if let Some(pending) = self.pending.get_mut(call_id) {
                    pending.result = true;
                    if pending.target.is_some() {
                        self.pending.remove(call_id);
                    }
                }
            }
            Event::SourceAdmitted { .. }
            | Event::RecordingStarted { .. }
            | Event::RecordingActivated
            | Event::RecordingEnded
            | Event::Protocol { .. }
            | Event::Delivery { .. }
            | Event::WorkerReady { .. }
            | Event::WorkerEnded { .. }
            | Event::OutputText { .. }
            | Event::ImageOmitted { .. }
            | Event::ImageRetained { .. }
            | Event::ProcessOutput { .. }
            | Event::EnvironmentDiscovered { .. }
            | Event::StartupFailed { .. }
            | Event::PythonEnvironmentAccepted { .. }
            | Event::RequirementsAccepted { .. }
            | Event::RequirementsSelected { .. }
            | Event::CellOutput { .. }
            | Event::SessionOutput { .. } => {}
        }
        Ok(changed)
    }
    pub(super) fn publish(
        &mut self,
        directory: &cap_std::fs::Dir,
        session: u64,
    ) -> Result<(), String> {
        let Some(mut first) = self
            .dirty
            .range((session, 0, SectionId::Startup)..)
            .take_while(|(id, _, _)| *id == session)
            .next()
            .copied()
        else {
            return Ok(());
        };
        self.dirty.retain(|(id, _, _)| *id != session);
        // A late result for a retired worker rebuilds from the spool into a
        // private replacement. Never reopen its managed file or keep it alive.
        let mut retired = None;
        let slot = self.active.get_mut(&session).unwrap_or(&mut retired);
        let fresh = slot.is_none();
        if fresh {
            let mut file = super::bundle::create_file(directory, ".session.md.tmp")
                .map_err(|e| e.to_string())?;
            writeln!(file, "# MCP Console session {session:03}\n\nRecorded source and assembled response previews.\nA transport write does not confirm that the client or model read a response.\nOmission notices are preserved; supplementary raw logs remain in Console capture and are not expanded here.\nThis live report may change while the recording is active.\n").map_err(|e| e.to_string())?;
            let end = file.stream_position().map_err(|e| e.to_string())?;
            *slot = Some(Published {
                file,
                sections: BTreeMap::new(),
                end,
            });
            first = *self
                .order
                .range((session, 0, SectionId::Startup)..)
                .next()
                .expect("session report sections");
        }
        let published = slot.as_mut().unwrap();
        let key = (first.1, first.2);
        let previous = published.sections.split_off(&key);
        let anchor = previous.first_key_value();
        let resume =
            anchor.filter(|(id, _)| **id == key && self.sections.contains_key(&(session, key.1)));
        let offset = resume
            .map(|(_, section)| section.content_end)
            .or_else(|| anchor.map(|(_, section)| section.start))
            .unwrap_or(published.end);
        published
            .file
            .seek(SeekFrom::Start(offset))
            .map_err(|e| e.to_string())?;
        // Ordinary updates append only new bytes to the last section. If a
        // later result belongs to an older interval, rewrite only that suffix;
        // the preceding report is never recopied or scanned.
        for &(id, sequence, section_id) in self.order.range(first..) {
            if id != session {
                break;
            }
            let section = &self.sections[&(id, section_id)];
            let Some(&(_, last_length)) = section.ranges.last() else {
                continue;
            };
            let prior = resume
                .filter(|(id, _)| **id == (sequence, section_id))
                .map(|(_, s)| s);
            let start = if let Some(prior) = prior {
                prior.start
            } else {
                let start = published
                    .file
                    .stream_position()
                    .map_err(|e| e.to_string())?;
                writeln!(published.file, "## {}\n", section_id.heading())
                    .map_err(|e| e.to_string())?;
                start
            };
            let (range, mut skip) = prior.map_or((0, 0), |s| s.resume);
            let mut spool = section
                .spool
                .lock()
                .map_err(|_| "report spool lock poisoned")?;
            for &(offset, length) in &section.ranges[range..] {
                let consumed = std::mem::take(&mut skip);
                if consumed == length {
                    continue;
                }
                spool
                    .seek(SeekFrom::Start(offset + consumed))
                    .map_err(|e| e.to_string())?;
                let copied = std::io::copy(
                    &mut (&mut *spool).take(length - consumed),
                    &mut published.file,
                )
                .map_err(|e| e.to_string())?;
                if copied != length - consumed {
                    return Err("report spool changed during publication".into());
                }
            }
            let content_end = published
                .file
                .stream_position()
                .map_err(|e| e.to_string())?;
            if let Some(confirmed) = section.completion {
                let note = if confirmed {
                    "Execution ended; completion confirmed."
                } else {
                    "Execution ended; completion not confirmed."
                };
                writeln!(published.file, "_{note}_\n").map_err(|e| e.to_string())?;
            }
            published.sections.insert(
                (sequence, section_id),
                PublishedSection {
                    start,
                    content_end,
                    resume: (section.ranges.len() - 1, last_length),
                },
            );
        }
        published.end = published
            .file
            .stream_position()
            .map_err(|e| e.to_string())?;
        published
            .file
            .set_len(published.end)
            .and_then(|()| published.file.flush())
            .map_err(|e| e.to_string())?;
        if fresh {
            directory
                .rename(".session.md.tmp", directory, "session.md")
                .map_err(|e| e.to_string())?;
        }
        Ok(())
    }
}
