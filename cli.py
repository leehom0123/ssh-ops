#!/usr/bin/env python3
"""SSH Client CLI - Command line entry point for ssh-ops.

Run `python cli.py --help` (or with no arguments) for full usage.
HELP below is the single source of truth for the usage text.
"""
import sys
import json
from pathlib import Path

import paramiko

sys.path.insert(0, str(Path(__file__).parent))
from ssh_client import pool, _normalize_path, load_yaml, unmangle_msys_argv

HELP = """SSH Client CLI

Usage:
    python cli.py list-servers
    python cli.py create-server <name> <config.yml>
    python cli.py update-server <name> <config.yml> [--replace]
    python cli.py copy-server <source> <new-name>
    python cli.py delete-server <name>
    python cli.py forget-host-key <name>
    python cli.py forget-host-key --host HOST [--port N]
    python cli.py <server> <command> [args...] [-s] [-t SECONDS]

Commands:
    list-servers                List all configured servers
    create-server <name> <file> Create a server from a YAML config
    update-server <name> <file> Merge a YAML config patch (--replace for full replace)
    copy-server <source> <name> Copy a server config to a new name
    delete-server <name>        Delete a server config
    forget-host-key <name>      Drop stored host keys for a server endpoint
                                (after a verified key rotation; the next
                                connection re-records under tofu)
    forget-host-key --host H    Same for a raw endpoint (--port for non-22)
    <server> run <cmd>          Run a command on remote server
    <server> run -              Read command from stdin (use quoted heredoc
                          <<'EOF' so the local shell won't expand $)
    <server> run-script <name>  Run an uploaded script (from scripts_dir)
    <server> alias <name>       Run an alias-defined command (sudo set in YAML)
    <server> upload <path>      Upload local script (-r = run after upload; -n NAME)
    <server> upload-file <local> <remote>  Upload one local file to an explicit path
    <server> download <remote> <local>  Download a file or dir from remote (-p PATTERN)
    <server> download-file <remote> <local>  Download one remote file to an explicit path
    <server> download-script <name> <local>  Download a file from scripts_dir
    <server> read-file <remote>     Read a remote TEXT file slice (-o BYTES
                                    offset, -l MAX bytes; text only, use
                                    download for binary)
    <server> write-file <remote>    Write stdin text to a remote file (-a
                                    to append; UTF-8, no shell quoting)
    <server> job-start <cmd>        Run a command in the background; survives
                                    timeouts and MCP restarts (bash servers;
                                    '-' reads the command from stdin)
    <server> job-status <id>        Job state + output tail (-n LINES)
    <server> job-kill <id>          Terminate a running job (whole group)
    <server> job-list               List jobs (--clean-days N drops old ones)
    <server> upload-all         Upload all scripts from alias definitions
    <server> list-scripts       List uploaded scripts on remote
    <server> list-aliases       List configured aliases (local, no SSH)

Common flags (work with ALL commands that connect to SSH):
    -s, --sudo            Execute the operation as root (requires sudo_password
                          in server config). For upload: stages via /tmp and
                          installs preserving original owner/mode (or matching
                          parent dir for new files). For download: stages via
                          /tmp + chown to user, then SFTPs (original file is
                          NEVER modified).
    -t, --timeout SECS    Command timeout in seconds
                          (default: server ``timeout`` from its YAML config)

Per-command flags:
    -n, --name NAME       (upload) Custom script name on remote
                          (job-status) Lines of job log to show
    -r, --run             (upload) Run script immediately after upload
    -p, --pattern PAT     (download) Regex pattern to filter filenames
    -x, --executable      (upload-file) Set execute permission on Unix
    -o, --offset N        (read-file) Byte offset to start from
    -l, --length N        (read-file) Max bytes to return
    -a, --append          (write-file) Append instead of overwrite
    -w, --workdir DIR     (job-start) Directory to run the job in
    --clean-days N        (job-list) Delete finished jobs older than N days
    --no-overwrite        (upload-file/download/download-file/download-script)
                          Fail if the destination already exists

Ephemeral target flags (connect without a YAML server entry):
    --host HOST           Use these instead of a server name: put the
    --user USER           subcommand first, e.g.
    --port N              `python cli.py run "uptime" --host H --user U
    --password P          --password P`. Works with run, upload-file,
    --key PATH            download, download-file, read-file, write-file
    --key-password P      and the job-* subcommands; alias and script-dir
    --shell SHELL         commands need a configured server. Nothing is
    --host-key-checking M written to the servers dir and the connection
                          closes when the command ends. --host-key-checking
                          (tofu|strict|insecure) overrides the global host
                          key policy for this connection only. Password
                          arguments are visible in the local process list
                          while the command runs. If the first payload word
                          is a subcommand name, put -- before that payload.

Flags are consumed from the END of the argument list only, so they must
appear after all positional arguments. Anything before the trailing flag
block stays verbatim in the command payload (e.g. `run "grep -s foo" -t 5`
passes `grep -s foo` unchanged).

Examples:
    python cli.py my-server run "uptime"
    python cli.py my-server run "apt update" -s
    python cli.py my-server run-script restart.sh -s
    python cli.py my-server alias healthcheck
    python cli.py my-server upload ./fix.sh -r -s
    python cli.py my-server download /var/log/secure ./secure.log -s
    python cli.py my-server upload-file ./config.json /etc/myapp/config.json -s
    python cli.py my-server download-file /etc/myapp/app.log ./app.log --no-overwrite
    python cli.py my-server read-file /var/log/app.log -o 12000 -l 4096
    python cli.py my-server write-file /etc/motd -a < note.txt
    python cli.py my-server job-start "apt full-upgrade -y" -s
    python cli.py my-server job-status job-20261113-101500-ab12cd
    python cli.py my-server job-list --clean-days 7
    python cli.py my-server list-scripts -s     # list root-owned scripts dir
    python cli.py run "uptime" --host 10.0.0.8 --user root --password '...'
"""

# All per-server flags flow through the single tail-consumer in main().
# Flags buried in the command payload are never consumed.
_BOOL_FLAGS = {"-s", "--sudo", "-r", "--run", "--no-overwrite", "-x", "--executable",
               "-a", "--append"}
_OPT_FLAGS = {"-t", "--timeout", "-n", "--name", "-p", "--pattern",
              "-o", "--offset", "-l", "--length", "-w", "--workdir",
              "--clean-days"}
_TARGET_OPTIONS = {"--host": "host", "--user": "user", "--port": "port",
                   "--password": "password", "--key": "key",
                   "--key-password": "key_password", "--shell": "shell",
                   "--host-key-checking": "host_key_checking"}

# Subcommands that work against an ad-hoc --host target (no server name).
_ADHOC_SUBCOMMANDS = {"run", "upload-file", "download", "download-file",
                      "read-file", "write-file",
                      "job-start", "job-status", "job-kill", "job-list"}
# Subcommands that need YAML-defined aliases or scripts_dir.
_ADHOC_UNSUPPORTED = {"alias", "list-aliases", "upload", "upload-all",
                      "run-script", "list-scripts", "download-script"}
_SERVER_SUBCOMMANDS = _ADHOC_SUBCOMMANDS | _ADHOC_UNSUPPORTED


def _extract_flag(args: list, *flags) -> bool:
    """Pop boolean flag from anywhere in args, return True if present."""
    found = False
    for f in flags:
        while f in args:
            args.remove(f)
            found = True
    return found


def _pop_tail_flags(tokens: list, bool_flags: set, opt_flags: set) -> dict:
    """Pop recognised flags from the TAIL of tokens only.

    Flags buried inside the command text (e.g. ``grep -s foo``) are not at
    the tail and therefore survive into the payload unchanged.
    Returns {flag: True} for booleans and {flag: value} for valued options.
    """
    found = {}
    while tokens:
        if tokens[-1] in bool_flags:
            found[tokens[-1]] = True
            tokens.pop()
        elif len(tokens) >= 2 and tokens[-2] in opt_flags:
            found[tokens[-2]] = tokens[-1]
            del tokens[-2:]
        else:
            break
    return found


def _flag_value(found: dict, *names):
    for n in names:
        if n in found:
            return found[n]
    return None


def _adhoc_tail(tokens: list):
    """Find the trailing options, consuming each value with its flag."""
    valued = _OPT_FLAGS | _TARGET_OPTIONS.keys()
    flags = {}
    payload_end = index = 0
    while index < len(tokens):
        flag = tokens[index]
        if flag in valued and index + 1 < len(tokens):
            flags.setdefault(flag, tokens[index + 1])
            index += 2
        elif flag in _BOOL_FLAGS:
            flags[flag] = True
            index += 1
        else:
            flags.clear()
            index += 1
            payload_end = index
    return tokens[:payload_end], flags


def _safe_json(payload) -> str:
    """Pretty-print JSON.

    Some legacy server configs contain literal ``\\udcxx`` escapes that YAML
    loads as real lone surrogates, which are unencodable in UTF-8. Fall back
    to ``ensure_ascii=True`` so the command still emits valid JSON instead of
    crashing the whole listing.
    """
    # json.dumps(ensure_ascii=False) itself never raises (it returns a str);
    # the UnicodeEncodeError only fires later at print/write, so proactively
    # test-encode here to decide whether the ASCII-escaped form is needed.
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(payload, indent=2, ensure_ascii=True)
    return text


def _stream_chunk(chunk: str, is_stderr: bool):
    """Real-time stream callback: echo remote output as it arrives."""
    (sys.stderr if is_stderr else sys.stdout).write(chunk)


def _write_result(result: dict) -> int:
    """Write a standard SSH result (plus optional immediate-run streams)
    and return its exit code."""
    for key in ("stdout", "run_stdout"):
        if result.get(key):
            sys.stdout.write(result[key])
    for key in ("stderr", "run_stderr"):
        if result.get(key):
            sys.stderr.write(result[key])
    return result.get("code", 1)


def _command_payload(payload: list) -> str:
    """Join positional args into a command, or read it from stdin for '-'."""
    if payload == ["-"]:
        command = sys.stdin.read()
        if not command.strip():
            print("Empty command read from stdin", file=sys.stderr)
            sys.exit(2)
        return command
    if "-" in payload:
        print("'-' must be the only command argument "
              "(reads the whole command from stdin)", file=sys.stderr)
        sys.exit(2)
    return " ".join(payload)


def _ephemeral_conn(flags: dict):
    """Build an unmanaged SSHConnection from the parsed --host target flags."""
    target = {field: flags[flag] for flag, field in _TARGET_OPTIONS.items()
              if flag in flags}
    if "port" in target:
        try:
            target["port"] = int(target["port"])
        except ValueError:
            raise ValueError("Invalid target.port: expected an integer") from None
    return pool.make_ephemeral(target)


def _parse_timeout(flags: dict):
    timeout_str = _flag_value(flags, "-t", "--timeout")
    if timeout_str is not None:
        try:
            return int(timeout_str)
        except ValueError:
            print(f"Invalid timeout: {timeout_str}", file=sys.stderr)
            sys.exit(2)
    return None


def _dispatch(first: str, rest: list):
    # list-servers
    if first == "list-servers":
        servers = pool.list_servers()
        print(_safe_json({"count": len(servers), "servers": servers}))
        return

    if first in ("create-server", "update-server"):
        if len(rest) < 2:
            print(f"Usage: python cli.py {first} <name> <config.yml>", file=sys.stderr)
            sys.exit(1)
        name = rest[0]
        config = load_yaml(_normalize_path(rest[1]))
        if first == "create-server":
            result = pool.create_server(name, config)
        else:
            result = pool.update_server(
                name, config, replace=_extract_flag(rest, "--replace")
            )
        print(_safe_json(result))
        return

    if first == "delete-server":
        if len(rest) != 1:
            print("Usage: python cli.py delete-server <name>", file=sys.stderr)
            sys.exit(1)
        print(_safe_json(pool.delete_server(rest[0])))
        return

    if first == "forget-host-key":
        tokens = list(rest)
        host_arg = port_arg = None
        index = 0
        while index < len(tokens):
            if tokens[index] in ("--host", "--port"):
                if index + 1 >= len(tokens):
                    print("Usage: python cli.py forget-host-key <name> | "
                          "forget-host-key --host HOST [--port N]",
                          file=sys.stderr)
                    sys.exit(1)
                if tokens[index] == "--host":
                    host_arg = tokens[index + 1]
                else:
                    port_arg = tokens[index + 1]
                del tokens[index:index + 2]
            else:
                index += 1
        if (len(tokens) > 1 or (tokens and host_arg is not None)
                or (not tokens and host_arg is None)):
            print("Usage: python cli.py forget-host-key <name> | "
                  "forget-host-key --host HOST [--port N]",
                  file=sys.stderr)
            sys.exit(1)
        if tokens and port_arg is not None:
            print("Error: --port applies to --host; a configured server "
                  "resolves its own port from its YAML", file=sys.stderr)
            sys.exit(2)
        port = 22
        if port_arg is not None:
            try:
                port = int(port_arg)
            except ValueError:
                print(f"Invalid --port: {port_arg}", file=sys.stderr)
                sys.exit(2)
        result = pool.forget_host_key(server_name=tokens[0] if tokens else None,
                                      host=host_arg, port=port)
        print(_safe_json(result))
        return

    if first == "copy-server":
        if len(rest) != 2:
            print("Usage: python cli.py copy-server <source> <new-name>", file=sys.stderr)
            sys.exit(1)
        result = pool.copy_server(rest[0], rest[1])
        print(_safe_json(result))
        return

    cmd = rest[0] if rest else None
    # A known second-word subcommand selects the configured-server syntax.
    # A leading -- marks an ad-hoc payload that starts with a subcommand name.
    if cmd not in _SERVER_SUBCOMMANDS:
        payload, flags = _adhoc_tail(rest[1:] if cmd == "--" else rest)
        if "--host" in flags:
            return _dispatch_adhoc(first, payload, flags)

    payload = rest[1:]
    flags = _pop_tail_flags(payload, _BOOL_FLAGS, _OPT_FLAGS)
    _run_on(pool.get(first), cmd, payload, flags, _parse_timeout(flags))


def _dispatch_adhoc(cmd: str, payload: list, flags: dict):
    if cmd in _ADHOC_UNSUPPORTED:
        print(f"Error: '{cmd}' needs a configured server: aliases and "
              "scripts_dir come from its YAML config; --host cannot "
              "replace a server entry", file=sys.stderr)
        sys.exit(1)
    if cmd not in _ADHOC_SUBCOMMANDS:
        print("Error: --host works with run, upload-file, download, "
              "download-file, read-file, write-file and the job-* "
              "subcommands", file=sys.stderr)
        sys.exit(2)
    timeout = _parse_timeout(flags)
    conn = _ephemeral_conn(flags)
    try:
        _run_on(conn, cmd, payload, flags, timeout)
    finally:
        conn.close()


def _run_on(conn, cmd: str, payload: list, flags: dict, requested_timeout):
    """Execute one per-server subcommand against an established connection."""
    sudo = ("-s" in flags) or ("--sudo" in flags)
    timeout = conn.timeout if requested_timeout is None else requested_timeout
    overwrite = not _flag_value(flags, "--no-overwrite")

    if cmd == "run" and payload:
        result = conn.run(
            _command_payload(payload), timeout=timeout, sudo=sudo,
            stream_cb=_stream_chunk,
        )
        sys.exit(result.get("code", 1))

    elif cmd == "alias" and payload:
        # sudo for alias is defined inside the YAML (per-alias `sudo: true`)
        result = conn.run_alias(payload[0], stream_cb=_stream_chunk)
        sys.exit(result.get("code", 1))

    elif cmd == "run-script" and payload:
        result = conn.run_script(payload[0], timeout=timeout, sudo=sudo,
                                 stream_cb=_stream_chunk)
        sys.exit(result.get("code", 1))

    elif cmd == "upload" and payload:
        result = conn.upload_script(
            _normalize_path(payload[0]),
            script_name=_flag_value(flags, "-n", "--name"),
            run_immediately=("-r" in flags) or ("--run" in flags),
            timeout=timeout, sudo=sudo,
        )
        sys.exit(_write_result(result))

    elif cmd == "upload-file" and len(payload) == 2:
        result = conn.upload_file(
            _normalize_path(payload[0]), payload[1], timeout, overwrite, sudo,
            executable=("-x" in flags) or ("--executable" in flags),
        )
        sys.exit(_write_result(result))

    elif cmd == "read-file" and len(payload) == 1:
        result = conn.read_file(
            payload[0],
            offset=int(_flag_value(flags, "-o", "--offset") or 0),
            max_bytes=int(_flag_value(flags, "-l", "--length") or 65536),
            sudo=sudo,
        )
        sys.stdout.write(result["stdout"])
        if not result["eof"]:
            print(f"\n[partial: bytes {result['offset']}-{result['next_offset']} "
                  f"of {result['size']}; continue with -o {result['next_offset']}]",
                  file=sys.stderr)
        return

    elif cmd == "write-file" and len(payload) == 1:
        # Content always comes from stdin (like `run -`), so quotes, $ and
        # newlines can never be mangled by the local shell.
        result = conn.write_file(
            payload[0], sys.stdin.read(),
            append=("-a" in flags) or ("--append" in flags),
            sudo=sudo,
        )
        sys.exit(_write_result(result))

    elif cmd == "job-start" and payload:
        # -t bounds the JOB's lifetime here (0 = runs until it finishes),
        # not the local wait like other commands.
        result = conn.job_start(
            _command_payload(payload),
            name=_flag_value(flags, "-n", "--name"),
            timeout=requested_timeout or 0,
            workdir=_flag_value(flags, "-w", "--workdir"),
            sudo=sudo,
        )
        print(_safe_json({"job_id": result["job_id"], "pid": result["pid"]}))
        return

    elif cmd == "job-status" and len(payload) == 1:
        print(_safe_json(conn.job_status(
            payload[0],
            tail_lines=int(_flag_value(flags, "-n", "--name") or 100))))
        return

    elif cmd == "job-kill" and len(payload) == 1:
        print(_safe_json(conn.job_kill(payload[0])))
        return

    elif cmd == "job-list":
        listed = conn.job_list(
            clean_days=int(_flag_value(flags, "--clean-days") or 0),
            sudo=sudo,
        )
        print(_safe_json({"count": listed["count"], "jobs": listed["jobs"]}))
        return

    elif cmd == "upload-all":
        sys.exit(_write_result(conn.upload_all_scripts(sudo=sudo)))

    elif cmd == "list-scripts":
        sys.exit(_write_result(conn.list_scripts(sudo=sudo)))

    elif cmd == "list-aliases":
        aliases = conn.list_aliases()
        print(_safe_json({"count": len(aliases), "aliases": aliases}))

    elif cmd == "download" and len(payload) >= 2:
        result = conn.download(payload[0], _normalize_path(payload[1]),
                               timeout=timeout,
                               pattern=_flag_value(flags, "-p", "--pattern"),
                               overwrite=overwrite, sudo=sudo)
        sys.exit(_write_result(result))

    elif cmd == "download-file" and len(payload) == 2:
        result = conn.download_file(payload[0], _normalize_path(payload[1]),
                                    timeout, overwrite, sudo)
        sys.exit(_write_result(result))

    elif cmd == "download-script" and len(payload) == 2:
        result = conn.download_script(payload[0], _normalize_path(payload[1]),
                                      timeout, overwrite, sudo)
        sys.exit(_write_result(result))

    else:
        print(f"Usage: python cli.py <server> <command>", file=sys.stderr)
        print(HELP, file=sys.stderr)
        sys.exit(1)


def main():
    # Git-Bash rewrites look-like-POSIX argv entries for native programs;
    # strip the added MSYS root back off so remote paths stay POSIX.
    sys.argv = unmangle_msys_argv(list(sys.argv))

    if len(sys.argv) < 2 or sys.argv[1] == "-h" or sys.argv[1] == "--help":
        print(HELP)
        sys.exit(0)

    first = sys.argv[1]
    rest = sys.argv[2:]

    try:
        _dispatch(first, rest)
    except (ValueError, RuntimeError, OSError, paramiko.SSHException) as exc:
        # Known operational errors: clean one-line message, no traceback.
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
