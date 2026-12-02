# BatchCommandLog.py
# Example how to log the progress of a batch command (PsCommand).
#
# While PsCommand.Run() executes the actions of a batch, the SDK updates the document's
# progress control: it sets the text to the title of the running action (and to details of
# long running steps) and emits kEventProgressDidChange. PDFix Desktop shows the same text in its
# status bar. This example writes it to a log instead:
#
#   [00:00.000] [  0%] Delete Annotations (TrapNet, PrinterMark)
#   [00:00.000] [  3%] Fix Parent Tree (Initial repair)
#   [00:00.000] [  5%] AutoTag (Preflight, Preserve Existing Tags)
#   ...
#
# After the run, PsCommand.SaveOutputToStream() returns a JSON with the result (status and
# report of changes) of every action, which is appended to the log as a summary:
#
#   Summary:
#     [OK]     Artifact Untagged Content (page_objects: 71)
#     [OK]     Fix Fonts (fonts: 4)
#     ...
#
# Note: the live log writes a line when the progress text changes, so consecutive actions with
# the same title show as one line there. The summary lists every action.

import json
import time

from pdfixsdk import (
    GetPdfix,
    PdfEventProcType,
    kDataFormatJson,
    kEventProgressDidChange,
    kPsReadOnly,
    kSaveFull,
    kSaveUncompressed,
)

from Utils import input_path, output_path, stream_to_data

open_path = input_path.joinpath("test.pdf").as_posix()
save_path = output_path.joinpath("BatchCommandLog.pdf").as_posix()
command_path = input_path.joinpath("make-accessible.json").as_posix()
log_path = output_path.joinpath("BatchCommandLog.log").as_posix()


class Log:
    """Writes every line to the console and to the log file."""

    def __init__(self, path):
        self.file = open(path, "w", encoding="utf-8")

    def write(self, line):
        print(line, flush=True)
        self.file.write(line + "\n")

    def close(self):
        self.file.close()


class CommandProgressLogger:
    """Listens to kEventProgressDidChange of one document while a batch command runs.

    Use it as a context manager around PsCommand.Run().
    """

    def __init__(self, pdfix, doc, log):
        self.pdfix = pdfix
        self.log = log
        self.progress = doc.GetProgressControl()
        if self.progress is None:
            raise RuntimeError(pdfix.GetError())
        self.last_text = ""
        self.start = time.monotonic()
        self.process_id = -1
        # keep a reference to the ctypes callback, otherwise it is garbage collected
        self.callback = PdfEventProcType(self._on_progress_did_change)

    def __enter__(self):
        if not self.pdfix.RegisterEvent(kEventProgressDidChange, self.callback, None):
            raise RuntimeError(self.pdfix.GetError())
        # Start the root process. The command runs its actions as sub-processes of it, so the
        # progress value goes from 0 to 1 over the whole batch (PDFix CLI and Desktop do the same).
        self.process_id = self.progress.StartProcess(1)
        return self

    def __exit__(self, exc_type, exc, tb):
        self.progress.EndProcess(self.process_id)
        self.pdfix.UnregisterEvent(kEventProgressDidChange, self.callback, None)
        return False

    def _on_progress_did_change(self, _data):
        # exceptions must not escape a callback called from native code
        try:
            event = self.pdfix.GetEvent()
            if event is None or event.GetType() != kEventProgressDidChange:
                return
            # ignore progress of other documents
            progress = event.GetProgressControl()
            if progress is None or progress.obj != self.progress.obj:
                return
            self._log_progress()
        except Exception as e:
            print(f"[WARNING]: progress callback failed: {e}")

    def _log_progress(self):
        text = self.progress.GetText()
        # The event is emitted also when only the progress value moves. Log a line only when the
        # text changes, i.e. when a new action or step starts.
        if not text or text == self.last_text:
            return
        self.last_text = text
        percent = round(self.progress.GetState() * 100)
        self.log.write(f"[{self._elapsed()}] [{percent:3d}%] {text}")

    def _elapsed(self):
        """Elapsed time as mm:ss.mmm."""
        ms = int((time.monotonic() - self.start) * 1000)
        return f"{ms // 60000:02d}:{(ms // 1000) % 60:02d}.{ms % 1000:03d}"


def read_output(pdfix, command):
    """Reads the command output JSON (PsCommand.SaveOutputToStream)."""
    stm = pdfix.CreateMemStream()
    if stm is None:
        return {}
    try:
        if not command.SaveOutputToStream(stm, kDataFormatJson, kSaveUncompressed):
            return {}
        return json.loads(bytearray(stream_to_data(stm)).decode("utf-8"))
    except ValueError:
        return {}  # no or invalid output, nothing to summarize
    finally:
        stm.Destroy()


def log_summary(pdfix, command, log):
    """Writes the result of every action of the batch."""
    commands = read_output(pdfix, command).get("commands", [])
    if not commands:
        return
    log.write("Summary:")
    for cmd in commands:
        title = cmd.get("title") or cmd.get("name") or "action"
        status = cmd.get("status", {})
        exit_code = int(status.get("exit_code", 0))
        if exit_code != 0:
            log.write(f"  [FAILED] {title} - {status.get('message', '')}")
            continue
        report = cmd.get("report", {})
        changes = ", ".join(f"{key}: {value}" for key, value in report.items())
        log.write(f"  [OK]     {title}" + (f" ({changes})" if changes else ""))


pdfix = GetPdfix()
if pdfix is None:
    raise RuntimeError("Pdfix initialization failed")

log = Log(log_path)
doc = None
cmd_stm = None

try:
    log.write(f"Batch command: {command_path}")
    log.write(f"Document: {open_path}")

    doc = pdfix.OpenDoc(open_path, "")
    if doc is None:
        raise RuntimeError(f"Unable to open PDF: {pdfix.GetError()}")

    command = doc.GetCommand()
    if command is None:
        raise RuntimeError(pdfix.GetError())

    cmd_stm = pdfix.CreateFileStream(command_path, kPsReadOnly)
    if cmd_stm is None or not command.LoadParamsFromStream(cmd_stm, kDataFormatJson):
        raise RuntimeError(pdfix.GetError())

    # log progress only while the command runs
    with CommandProgressLogger(pdfix, doc, log):
        ok = command.Run()
    error = "" if ok else pdfix.GetError()  # read the SDK error before other calls reset it

    # the output is available also when an action failed
    log_summary(pdfix, command, log)

    if not ok:
        log.write(f"Batch command failed: {error}")
        raise RuntimeError(error)

    if not doc.Save(save_path, kSaveFull):
        raise RuntimeError(pdfix.GetError())
    log.write(f"Saved: {save_path}")

finally:
    if cmd_stm is not None:
        cmd_stm.Destroy()
    if doc is not None:
        doc.Close()
    log.close()
