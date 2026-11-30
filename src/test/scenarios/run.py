#!/usr/bin/env python3
"""CLI scenario runner: drives the C binary against transcripts and
compares normalised output with reviewed expected files.

  <group>/<name>.env    key=value: argv (repeat), stdin, env, tags
  <group>/<name>.out    expected stdout after normalization
  <group>/<name>.err    expected stderr after normalization
  <group>/<name>.code   expected exit code
  (optional) file=<path> lines snapshot home-relative paths after the run
  into <name>.files, modes included
  mock=1 serves fixture APIs on a private loopback port. mock=fanout-error
  and mock=fanout-empty also handle built-in provider requests locally.
  {platform}, {profile}, {arch}, and {arch_alt} in expected files refer to
  the expected native platform. {profile} also works in setup filenames
  and file= paths. The suite needs GPG on PATH before resetting fixture PATHs.

Expected files are written by --update from reviewed output, never
hand-typed. Normalization maps volatile paths, ids and host facts to
<PLACEHOLDERS>. C reads $HOME; every scenario gets a throwaway home.

  src/test/scenarios/run.py --bin ./build/ape-get [group [group/case ...]]
"""
import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCEN = Path(__file__).resolve().parent
MOCK_ADDRESS = "127.0.0.1:18081"  # stable address in reviewed fixtures


def native_parameters():
    system = platform.system()
    machine = platform.machine().lower()
    arch, alt = {
        "amd64": ("x86_64", "x86-64"), "x86_64": ("x86_64", "x86-64"),
        "arm64": ("aarch64", "arm64"), "aarch64": ("aarch64", "arm64"),
    }[machine]
    return {"platform": f"{system} {arch}",
            "profile": ".zshrc" if system == "Darwin" else ".profile",
            "arch": arch, "arch_alt": alt}


def expand(text, values):
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


def write_expected(path, actual, parameters):
    # Keep explicit template tokens when refreshing a native golden.
    previous = path.read_text() if path.exists() else ""
    for key, value in parameters.items():
        token = "{" + key + "}"
        if token in previous:
            actual = actual.replace(value, token)
    path.write_text(actual)


def normalize(text: str, state: str, install: str, home: str = "",
              mock_address: str = MOCK_ADDRESS) -> str:
    t = text.replace(state, "<STATE_ROOT>").replace(install, "<INSTALL_ROOT>")
    if home:
        t = t.replace(home, "<HOME>")
    t = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z", "<INSTANT>", t)
    t = re.sub(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
               r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b", "<UUID>", t)
    # manifest_sha256 covers bytes containing a wall-clock timestamp, so a
    # crash-window journal digest varies per run; mask like the ids above
    t = re.sub(r'"manifest_sha256"\s*:\s*"[0-9a-f]{64}"',
               '"manifest_sha256": "<SHA>"', t)
    t = re.sub(r"\b\d{13}-", "<EPOCH_MILLIS>-", t)   # backup dir names
    t = re.sub(r"\.corrupt-\d+", ".corrupt-<EPOCH_MILLIS>", t)
    # transaction ids are random hex; journals and staged names pin
    # them as <ID> so a crash-window fixture stays deterministic
    t = re.sub(r"\.tmp-[0-9a-f]{16}", ".tmp-<ID>", t)
    t = re.sub(r'"id"\s*:\s*"[0-9a-f]{16}"', '"id": "<ID>"', t)
    t = re.sub(r"\b\d+ bytes? free\b", "<FREE_BYTES> free", t)
    t = re.sub(r"Free space: (?:\d+(?:\.\d+)? [KMGT]B|unknown)",
               "Free space: <FREE>", t)
    t = re.sub(r'"free_bytes":\d+', '"free_bytes":<FREE_BYTES>', t)
    t = re.sub(r"Low disk space at \S+: (?:\S+ )?free, need \d+ MB",
               "Low disk space at <INSTALL_ROOT>: <FREE> free, need 100 MB", t)
    t = re.sub(r"Signature tool: (\S+) (available|missing)",
               r"Signature tool: \1 <TOOL_STATE>", t)
    # availability lines depend on the host: probe results
    # (tor/rnsd/wine) vary per machine, so pin only the label
    t = re.sub(r"Compatibility tools: .*", "Compatibility tools: <WINE>", t)
    t = re.sub(r"Tor status: .*", "Tor status: <TOR>", t)
    t = re.sub(r"Reticulum status: .*", "Reticulum status: <RETICULUM>", t)
    t = re.sub(r'"available":(?:true|false)', '"available":<TOOL_AVAILABLE>', t)
    t = t.replace(mock_address, MOCK_ADDRESS)
    t = t.replace("ape-get.com", "<ENTRYPOINT>")
    return t


def load(path: Path):
    env = {"argv": [], "stdin": "", "env": {}, "tags": "any"}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        k, _, v = line.partition("=")
        if k == "argv":
            env["argv"].append(v)
        elif k == "stdin":
            env["stdin"] = v
        elif k == "env":
            # test-only env hooks mirror the original tests' approach:
            # "use reflection to set the private fields - replace with
            # dependency injection framework"
            key, _, val = v.partition("=")
            env["env"][key] = val
        elif k == "file":
            env.setdefault("file", []).append(v)
        elif k:
            env[k] = v
    return env


def dump_files(home: str, rels, state: str, install: str, mock_address: str) -> str:
    """Post-run snapshot of listed paths (relative to the fake home) for
    the .files fixtures; absent paths are pinned as such so deletions
    (e.g. --no-desktop) are observable. An entry containing * is a glob
    (crash-window fixtures stage under random ids; the header's id is
    normalised so the snapshot stays stable — literal names are
    printed as written)."""
    import glob as _glob
    import stat as st
    out = []
    for rel in rels:
        if "*" in rel:
            names = [str(Path(home) / n).removeprefix(str(home) + "/")
                     for n in sorted(_glob.glob(str(Path(home) / rel)))]
        else:
            names = [rel]
        for one in names:
            p = Path(one) if one.startswith("/") else Path(home) / one
            # glob names may carry random generation dirs (backups/) —
            # mask the header exactly like bodies so the golden stays stable
            head = normalize(one, state, install, home, mock_address) if "*" in rel else one
            if p.is_file():
                mode = st.S_IMODE(p.stat().st_mode)
                body = normalize(p.read_text(errors="replace"),
                                 state, install, home, mock_address)
                out.append(f"--- {head} ({mode:04o}) ---\n{body}")
            elif p.is_symlink():
                # for links that don't resolve to a file, pin the target itself
                import os as _os
                tgt = normalize(_os.readlink(p), state, install, home, mock_address)
                out.append(f"--- {head} (symlink) ---\n{tgt}\n")
            else:
                out.append(f"--- {head} (absent) ---\n")
    return "".join(out)


def seed(home: str, case_dir: Path, name: str, parameters, mock_address: str):
    """Copy the scenario's setup/ tree into the fake home, expanding
    {home}. Fixtures are inputs, so hand-writing them is
    fine — the binary's behaviour against them is what the check pins.
    Conventions: *.exec lands chmod-0755; a whole-file "{b64:...}" is
    base64-decoded (binary fixtures stay ASCII in the repo); a
    whole-file "{symlink:target}" becomes a symlink (target may be
    absolute or relative to the link's directory); a
    <dir>/<file>.modeNNN sentinel is not copied — when <file> exists
    beside it, the copied file is chmod'ed NNN, otherwise the sentinel's
    directory becomes 0700 (gpg demands that).
    """
    setup = case_dir / f"{name}.setup"
    import re as _re
    pending = []   # (target Path, mode) applied after the copy pass
    for f in sorted(p for p in setup.rglob("*") if p.is_file()):
        rel = Path(expand(str(f.relative_to(setup)), parameters))
        m = _re.match(r"^(.*)\.mode([0-7]{3})$", f.name)
        if m:
            stem = m.group(1)
            if (f.parent / stem).is_file():
                pending.append(
                    (Path(home) / rel.parent / stem, int(m.group(2), 8)))
            else:
                d = Path(home) / rel.parent
                d.mkdir(parents=True, exist_ok=True)
                d.chmod(0o700)
            continue
        if f.name.endswith(".exec"):
            rel = rel.with_name(f.name[:-len(".exec")])
        dst = Path(home) / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        text = (expand(f.read_text(), parameters | {"home": home})
                .replace(MOCK_ADDRESS, mock_address))
        import base64 as _b64
        if text.startswith("{symlink:"):
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.is_symlink() or dst.exists():
                dst.unlink()
            dst.symlink_to(text.rstrip("\n")[len("{symlink:"):-1])
            continue
        if text.startswith("{b64:") and text.endswith("}"):
            dst.write_bytes(_b64.b64decode(text[5:-1]))
        else:
            dst.write_text(text)
        if f.name.endswith(".exec"):
            dst.chmod(0o755)
    for p, mode in pending:
        p.chmod(mode)


def start_mock(fixture_dir: Path, ready: Path, mode: str):
    """Boot a private HTTPS fixture and read the port it bound."""
    with ready.with_suffix(".log").open("w+") as log:
        p = subprocess.Popen([sys.executable, str(SCEN / "mock_provider.py"),
                              str(fixture_dir), "--ready-file", str(ready),
                              "--mode", mode], stdout=log, stderr=log)
        until = time.monotonic() + 10
        while time.monotonic() < until and p.poll() is None:
            if ready.exists():
                return p, f"127.0.0.1:{int(ready.read_text())}"
            time.sleep(0.02)
        p.terminate()
        p.wait(timeout=5)
        log.seek(0)
        raise RuntimeError(f"mock provider did not come up: {log.read()}")


def run_case(case_dir: Path, name: str, cmd, update: bool, parameters, gpg: str) -> bool:
    spec = load(case_dir / f"{name}.env")
    # GPG uses Unix sockets under the fixture keyring. The whole home path
    # must stay short, including on macOS with its long default TMPDIR.
    with tempfile.TemporaryDirectory(prefix="ag-", dir="/tmp" if os.name == "posix" else None) as td:
        home = str(Path(td).resolve())
        state = home + "/.local/share/github-release-manager"
        install = home + "/.local/bin"
        tools = Path(home, ".test-tools")
        tools.mkdir()
        (tools / "gpg").symlink_to(gpg)
        mock = None
        mock_address = MOCK_ADDRESS
        try:
            if spec.get("mock"):
                mock, mock_address = start_mock(case_dir / f"{name}.mock",
                                                Path(home, ".mock-ready"), spec["mock"])
            seed(home, case_dir, name, parameters, mock_address)
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith("APEGET_")}
            env.update({"HOME": home, "USERPROFILE": home, "LC_ALL": "C",
                        "TZ": "UTC", "TERM": "dumb", "NO_COLOUR": "1",
                        "PATH": "/usr/bin:/bin", "APEGET_NO_SELF": "1"})
            # Keep config and signing state within the fixture home.
            for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "GNUPGHOME", "GPG_AGENT_INFO"):
                env.pop(key, None)

            def fixture_value(value):
                return expand(value, parameters | {"home": home}).replace(MOCK_ADDRESS, mock_address)

            env.update({key: fixture_value(value) for key, value in spec["env"].items()})
            # Intentional fixture stubs in bin/ take precedence over real GPG.
            env["PATH"] += os.pathsep + str(tools)
            if mock:
                env["APEGET_CA_BUNDLE"] = str(SCEN / "tls" / "cert.pem")
            argv = [fixture_value(arg) for arg in spec["argv"]]
            r = subprocess.run(cmd + argv, input=spec["stdin"], capture_output=True,
                               encoding="utf-8", env=env, timeout=60)
        finally:
            if mock:
                mock.terminate()
                mock.wait(timeout=10)
        out = normalize(r.stdout, state, install, home, mock_address)
        err = normalize(r.stderr, state, install, home, mock_address)
        e_out, e_err, e_code = (".out", ".err", ".code")
        files_key = [fixture_value(f)
                     for f in spec.get("file", [])]
        if update:
            if files_key:
                write_expected(case_dir / f"{name}.files",
                               dump_files(home, files_key, state, install, mock_address), parameters)
            write_expected(case_dir / f"{name}{e_out}", out, parameters)
            write_expected(case_dir / f"{name}{e_err}", err, parameters)
            (case_dir / f"{name}{e_code}").write_text(str(r.returncode))
            print(f"  updated: {case_dir.name}/{name}")
            return True
        ok = True
        for fname, got in ((f"{name}{e_out}", out), (f"{name}{e_err}", err)):
            f = case_dir / fname
            want = expand(f.read_text(), parameters) if f.exists() else ""
            if got != want:
                ok = False
                print(f"FAIL {case_dir.name}/{name} [{fname}]\n"
                      f"--- want ---\n{want}--- got ----\n{got}")
        code_file = case_dir / f"{name}{e_code}"
        want_code = int(code_file.read_text()) if code_file.exists() else 0
        if r.returncode != want_code:
            ok = False
            print(f"FAIL {case_dir.name}/{name} [exit] "
                  f"want {want_code}, got {r.returncode}")
        # operation history: <case>.log expectations are hand-written
        # (never --update'd) and diffed against the run.
        log_expected = case_dir / f"{name}.log"
        if log_expected.exists():
            got_log = ""
            p = Path(state) / "grm_updates.log"
            if p.exists():
                got_log = normalize(p.read_text(), state, install, home, mock_address)
            want_log = expand(log_expected.read_text(), parameters)
            if got_log != want_log:
                ok = False
                print(f"FAIL {case_dir.name}/{name} [{name}.log]\n"
                      f"--- want ---\n{log_expected.read_text()}"
                      f"--- got ----\n{got_log}")
        # file-content snapshots (.files), e.g. .desktop entries where
        # C adds hardened keys
        if files_key:
            gf = case_dir / f"{name}.files"
            got_files = dump_files(home, files_key, state, install, mock_address)
            want = expand(gf.read_text(), parameters) if gf.exists() else ""
            if got_files != want:
                ok = False
                print(f"FAIL {case_dir.name}/{name} [.files]\n"
                      f"--- want ---\n{want}--- got ----\n{got_files}")
        return ok


def git_ignored_fixtures():
    """Fixture files under this tree that .gitignore swallows.

    A fixture no clone contains makes the case pass here and fail in CI, and
    nothing in the run says which of the two happened: `*.com` in .gitignore
    once swallowed ten portable-executable fixtures, and the failure came out
    as `Could not install`, three digits of mode and a vanished file. Asking
    git is the only way to see it before committing. Empty when there is
    nothing ignored, or when git cannot be asked.
    """
    import subprocess
    try:
        r = subprocess.run(
            ["git", "-C", str(SCEN), "ls-files", "--others", "--ignored",
             "--exclude-standard", "--", "."],
            capture_output=True, text=True)
    except OSError:
        return []
    return sorted(r.stdout.split()) if r.returncode == 0 else []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", required=True, help="C binary path")
    ap.add_argument("--update", action="store_true",
                  help="rewrite expected files from the run")
    ap.add_argument("select", nargs="*", help="groups or group/case")
    a = ap.parse_args()
    cmd = [a.bin]
    gpg = shutil.which("gpg")
    if not gpg:
        ap.error("GPG is required for the CLI scenarios")
    gpg = str(Path(gpg).resolve())
    try:
        parameters = native_parameters()
    except KeyError:
        ap.error(f"unsupported host architecture: {platform.machine()}")
    os.umask(0o022)

    ignored = git_ignored_fixtures()
    if ignored:
        print("scenario fixtures that git ignores, so no clone has them and "
              "the cases seeding them cannot run there. Land them at the same "
              "path with the runner's .exec suffix, or name them outside the "
              "pattern:")
        for line in ignored:
            print(f"  {line}")
        sys.exit(1)

    all_cases = [(d, f.stem) for d in sorted(p for p in SCEN.iterdir() if p.is_dir())
                 for f in sorted(d.glob("*.env"))]
    cases = all_cases
    if a.select:
        cases = [c for c in all_cases if any(
            s == c[0].name or s == f"{c[0].name}/{c[1]}" for s in a.select)]
    if not cases:
        # an empty selection is a typo'd group, never a passing suite
        sys.exit(f"error: no cases matched {a.select or 'the suite'} "
                 f"(groups: {' '.join(sorted({c[0].name for c in all_cases}))})")

    passed = sum(run_case(case_dir, name, cmd, a.update, parameters, gpg)
                 for case_dir, name in cases)
    failed = len(cases) - passed
    print(f"{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
