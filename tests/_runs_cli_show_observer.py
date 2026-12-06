"""Test-only child bootstrap for observing romper CLI show SQLite reads."""

import argparse
import inspect
import json
import os
import re
import runpy
import selectors
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

RELEASE_TOKEN = b"go\n"
MAX_RELEASE_BYTES = 64

_SQL_TOKEN_RE = re.compile(
    r"'(?:''|[^'])*'|/\*.*?\*/|--[^\n]*",
    re.DOTALL,
)
_PRAGMA_QUERY_ONLY_ON_RE = re.compile(
    r"PRAGMA\s+(?:main\.)?query_only\s*"
    r"(?:=\s*(?:ON|1|TRUE)|\(\s*(?:ON|1|TRUE)\s*\))\s*;?",
    re.IGNORECASE,
)
_PRAGMA_QUERY_ONLY_OFF_RE = re.compile(
    r"PRAGMA\s+(?:main\.)?query_only\s*"
    r"(?:=\s*(?:OFF|0|FALSE)|\(\s*(?:OFF|0|FALSE)\s*\))\s*;?",
    re.IGNORECASE,
)
_BEGIN_READ_RE = re.compile(
    r"BEGIN(?:\s+DEFERRED)?(?:\s+TRANSACTION)?\s*;?",
    re.IGNORECASE,
)
_BEGIN_ANY_RE = re.compile(r"BEGIN\b", re.IGNORECASE)
_TX_END_RE = re.compile(
    r"(?:COMMIT|END|ROLLBACK)(?:\s+TRANSACTION)?\s*;?",
    re.IGNORECASE,
)
_SELECT_START_RE = re.compile(r"(?:SELECT|WITH)\b", re.IGNORECASE)


def _table_ref_re(table: str) -> re.Pattern[str]:
    schema = r'(?:(?:"main"|`main`|\[main\]|main)\s*\.\s*)?'
    ident = rf'(?:"{table}"|`{table}`|\[{table}\]|{table}(?![\w$]))'
    return re.compile(rf"\b(?:FROM|JOIN)\s+{schema}{ident}", re.IGNORECASE)


_TABLE_RUNS_RE = _table_ref_re("runs")
_TABLE_EVENTS_RE = _table_ref_re("events")


def _normalize_sql(sql: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        return "''" if token.startswith("'") else " "

    return _SQL_TOKEN_RE.sub(_replace, sql).strip()


@dataclass
class _ConnectionTrace:
    used_uri: bool
    file_uri: bool
    mode_ro: bool
    no_immutable_param: bool
    query_only_enabled: bool = False
    tx_epoch: int = 0
    active_explicit_tx: int = 0
    saw_any_read: bool = False
    explicit_begin_before_reads: bool = False
    runs_in_tx: list[bool] = field(default_factory=list)
    events_in_tx: list[bool] = field(default_factory=list)
    runs_tx_epochs: list[int] = field(default_factory=list)
    events_tx_epochs: list[int] = field(default_factory=list)

    def on_sql(self, sql: str, *, in_transaction: bool) -> None:
        cleaned = _normalize_sql(sql)
        if not cleaned:
            return
        if _PRAGMA_QUERY_ONLY_ON_RE.fullmatch(cleaned):
            self.query_only_enabled = True
            return
        if _PRAGMA_QUERY_ONLY_OFF_RE.fullmatch(cleaned):
            self.query_only_enabled = False
            return
        if _BEGIN_READ_RE.fullmatch(cleaned):
            self.tx_epoch += 1
            self.active_explicit_tx = self.tx_epoch
            return
        if _BEGIN_ANY_RE.match(cleaned):
            self.active_explicit_tx = 0
            return
        if _TX_END_RE.fullmatch(cleaned):
            self.active_explicit_tx = 0
            return
        if not _SELECT_START_RE.match(cleaned):
            return

        queries_runs = bool(_TABLE_RUNS_RE.search(cleaned))
        queries_events = bool(_TABLE_EVENTS_RE.search(cleaned))
        if not queries_runs and not queries_events:
            return

        if not self.saw_any_read:
            self.saw_any_read = True
            self.explicit_begin_before_reads = (
                self.active_explicit_tx > 0 and in_transaction
            )

        epoch = self.active_explicit_tx if in_transaction else 0
        if queries_runs:
            self.runs_in_tx.append(in_transaction)
            self.runs_tx_epochs.append(epoch)
        if queries_events:
            self.events_in_tx.append(in_transaction)
            self.events_tx_epochs.append(epoch)

    @property
    def runs_queried(self) -> bool:
        return bool(self.runs_in_tx)

    @property
    def events_queried(self) -> bool:
        return bool(self.events_in_tx)

    @property
    def runs_queried_in_transaction(self) -> bool:
        return self.runs_queried and all(self.runs_in_tx)

    @property
    def events_queried_in_transaction(self) -> bool:
        return self.events_queried and all(self.events_in_tx)

    @property
    def runs_and_events_same_transaction(self) -> bool:
        if not (
            self.runs_queried_in_transaction
            and self.events_queried_in_transaction
            and self.explicit_begin_before_reads
        ):
            return False
        epochs = set(self.runs_tx_epochs) | set(self.events_tx_epochs)
        return len(epochs) == 1 and next(iter(epochs)) > 0


def _inspect_uri(database: object, *, uri: bool) -> tuple[bool, bool, bool, bool]:
    used_uri = bool(uri)
    if not used_uri or not isinstance(database, (str, bytes)):
        return used_uri, False, False, False
    raw_uri = (
        database.decode("utf-8", errors="replace")
        if isinstance(database, bytes)
        else database
    )
    parsed = urlsplit(raw_uri)
    file_uri = parsed.scheme == "file"
    if not file_uri:
        return used_uri, False, False, False
    query_params = parse_qs(parsed.query, keep_blank_values=True)
    lower_keys = {key.lower() for key in query_params}
    mode_values = [
        value
        for key, values in query_params.items()
        if key.lower() == "mode"
        for value in values
    ]
    mode_ro = mode_values == ["ro"]
    no_immutable_param = "immutable" not in lower_keys
    return used_uri, file_uri, mode_ro, no_immutable_param


def _summarize_traces(records: list[_ConnectionTrace]) -> dict[str, bool]:
    single = len(records) == 1
    primary = records[0] if single else None
    return {
        "events_queried": bool(primary is not None and primary.events_queried),
        "events_queried_in_transaction": bool(
            primary is not None and primary.events_queried_in_transaction
        ),
        "explicit_begin_before_reads": bool(
            primary is not None and primary.explicit_begin_before_reads
        ),
        "file_uri": bool(primary is not None and primary.file_uri),
        "mode_ro": bool(primary is not None and primary.mode_ro),
        "no_immutable_param": bool(primary is not None and primary.no_immutable_param),
        "query_only_enabled": bool(primary is not None and primary.query_only_enabled),
        "runs_and_events_same_transaction": bool(
            primary is not None and primary.runs_and_events_same_transaction
        ),
        "runs_queried": bool(primary is not None and primary.runs_queried),
        "runs_queried_in_transaction": bool(
            primary is not None and primary.runs_queried_in_transaction
        ),
        "single_connection": single,
        "used_uri": bool(primary is not None and primary.used_uri),
    }


def _install_show_read_observer() -> list[_ConnectionTrace]:
    records: list[_ConnectionTrace] = []
    original_connect = sqlite3.connect

    def wrapped_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        database = args[0] if args else kwargs.get("database")
        uri = bool(args[7] if len(args) > 7 else kwargs.get("uri", False))
        used_uri, file_uri, mode_ro, no_immutable_param = _inspect_uri(
            database, uri=uri
        )
        trace = _ConnectionTrace(
            used_uri=used_uri,
            file_uri=file_uri,
            mode_ro=mode_ro,
            no_immutable_param=no_immutable_param,
        )
        records.append(trace)

        if len(args) > 5:
            base_factory = args[5]
        else:
            base_factory = kwargs.get("factory", sqlite3.Connection)
        if not (
            isinstance(base_factory, type)
            and issubclass(base_factory, sqlite3.Connection)
        ):
            base_factory = sqlite3.Connection

        class _ObservedConnection(base_factory):  # type: ignore[valid-type, misc]
            def __init__(self, *conn_args: object, **conn_kwargs: object) -> None:
                super().__init__(*conn_args, **conn_kwargs)
                self.set_trace_callback(self._observe_sql)

            def _observe_sql(self, sql: str) -> None:
                trace.on_sql(sql, in_transaction=bool(self.in_transaction))

            def commit(self) -> None:
                try:
                    super().commit()
                finally:
                    trace.active_explicit_tx = 0

            def rollback(self) -> None:
                try:
                    super().rollback()
                finally:
                    trace.active_explicit_tx = 0

        if len(args) > 5:
            call_args = list(args)
            call_args[5] = _ObservedConnection
            return original_connect(*call_args, **kwargs)
        call_kwargs = dict(kwargs)
        call_kwargs["factory"] = _ObservedConnection
        return original_connect(*args, **call_kwargs)

    sqlite3.connect = wrapped_connect  # type: ignore[assignment]
    return records


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = os.write(fd, view[written:])
        if count <= 0:
            raise OSError("short write on synchronization pipe")
        written += count


def _read_bounded_release(fd: int, *, timeout: float) -> bytes:
    deadline = time.monotonic() + timeout
    buf = bytearray()
    selector = selectors.DefaultSelector()
    selector.register(fd, selectors.EVENT_READ)
    try:
        while b"\n" not in buf and len(buf) < MAX_RELEASE_BYTES:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for release pipe")
            if not selector.select(timeout=remaining):
                raise TimeoutError("timed out waiting for release pipe")
            chunk = os.read(fd, MAX_RELEASE_BYTES - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
    finally:
        selector.unregister(fd)
        selector.close()
    return bytes(buf)


def _install_pre_settlement_pause(
    *,
    ready_fd: int,
    release_fd: int,
    timeout: float,
) -> list[int | None]:
    from romper.runs.store import RunStore

    os.set_inheritable(ready_fd, False)
    os.set_inheritable(release_fd, False)
    open_fds: list[int | None] = [ready_fd, release_fd]

    original_complete_run = RunStore.complete_run
    signature = inspect.signature(original_complete_run)
    paused = False

    def wrapped_complete_run(self: object, *args: object, **kwargs: object) -> object:
        nonlocal paused
        if not paused:
            paused = True
            bound = signature.bind(self, *args, **kwargs)
            bound.apply_defaults()
            run_id = bound.arguments.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                raise RuntimeError("expected run_id before settlement pause")
            if open_fds[0] is not None:
                _write_all(open_fds[0], f"{run_id}\n".encode())
                os.close(open_fds[0])
                open_fds[0] = None
            if open_fds[1] is None:
                raise RuntimeError("release pipe already closed")
            try:
                token = _read_bounded_release(open_fds[1], timeout=timeout)
            finally:
                if open_fds[1] is not None:
                    os.close(open_fds[1])
                    open_fds[1] = None
            if token != RELEASE_TOKEN:
                raise RuntimeError("release pipe did not receive release token")
        return original_complete_run(self, *args, **kwargs)

    RunStore.complete_run = wrapped_complete_run  # type: ignore[method-assign]
    return open_fds


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in raw_argv:
        raise SystemExit("show observer requires '--' before romper CLI arguments")
    split_index = raw_argv.index("--")
    driver_argv = raw_argv[:split_index]
    cli_argv = raw_argv[split_index + 1 :]

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--mode",
        required=True,
        choices=("observe-show", "pause-before-settlement"),
    )
    parser.add_argument("--observer", type=Path)
    parser.add_argument("--ready-fd", type=int)
    parser.add_argument("--release-fd", type=int)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--romper-bin", type=Path, required=True)
    parsed = parser.parse_args(driver_argv)

    if not parsed.romper_bin.is_file() or not os.access(parsed.romper_bin, os.X_OK):
        raise SystemExit(
            f"installed romper console script not found: {parsed.romper_bin}"
        )

    if parsed.mode == "observe-show":
        if parsed.observer is None:
            raise SystemExit("observe-show mode requires --observer")
        records = _install_show_read_observer()
        try:
            sys.argv = [str(parsed.romper_bin), *cli_argv]
            runpy.run_path(str(parsed.romper_bin), run_name="__main__")
            return 0
        finally:
            parsed.observer.write_text(
                json.dumps(_summarize_traces(records), sort_keys=True),
                encoding="utf-8",
            )

    if parsed.ready_fd is None or parsed.release_fd is None:
        raise SystemExit(
            "pause-before-settlement mode requires --ready-fd and --release-fd"
        )
    open_fds = _install_pre_settlement_pause(
        ready_fd=parsed.ready_fd,
        release_fd=parsed.release_fd,
        timeout=parsed.timeout,
    )
    try:
        sys.argv = [str(parsed.romper_bin), *cli_argv]
        runpy.run_path(str(parsed.romper_bin), run_name="__main__")
        return 0
    finally:
        for index, fd in enumerate(open_fds):
            if fd is not None:
                os.close(fd)
                open_fds[index] = None


if __name__ == "__main__":
    raise SystemExit(main())
