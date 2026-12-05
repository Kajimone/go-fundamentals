#!/usr/bin/env python3
"""Go Trading Foundations - task checker.

Run it from the root of your go-trading-foundations repository:

    python3 checker/check.py                 # every project folder found in the repo
    python3 checker/check.py hello_world     # only some folders
    python3 checker/check.py -v hello_world  # also show the full expected / actual output

For each task whose files exist, it runs the same commands as the example on the
site, in a temporary copy of the folder (your files are never changed), and
compares the output with the example, character for character.

  OK       the output matches the example
  FAIL     it doesn't: the first differences are shown
  -        not started (its files don't exist yet)
  manual   needs something this checker can't run (Docker, PostgreSQL, live data,
           a deliberately broken program...): compare with the site yourself

Exit status: 1 if a task you started fails, 0 otherwise.
Needs only Python 3 and Go.
"""
import difflib, json, os, re, shutil, signal, socket, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = json.load(open(os.path.join(HERE, "tasks.json"))) if os.path.exists(os.path.join(HERE, "tasks.json")) else {"pages": []}
COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def c(code, s):
    return f"\033[{code}m{s}\033[0m" if COLOR else s


def normalize(s, rundir, folder):
    s = s.replace("\r", "")
    if rundir:
        s = s.replace(rundir, "/tmp/gtfrun/" + folder)
    s = re.sub(r"(?m)^(ok|FAIL)\s+(\S+)\s+(\(cached\)|\d+\.\d+s)", r"\1 \2 N.NNs", s)
    s = re.sub(r"\(\d+\.\d+s\)", "(N.NNs)", s)
    s = re.sub(r"bash: line \d+: ", "bash: ", s)
    # error messages quote names with ‘ ’ or ' ' depending on the machine's language settings
    s = s.replace("\u2018", "'").replace("\u2019", "'")
    # Go prints these while it fetches a newer Go version or a module the first time: not part of your output
    s = re.sub(r"(?m)^go: (downloading|finding module|found) .*\n", "", s)
    return s


def port_open(port):
    with socket.socket() as so:
        so.settimeout(0.3)
        return so.connect_ex(("127.0.0.1", port)) == 0


def run_cmds(cmds, cwd, env, timeout):
    """Run consecutive commands in one bash, keeping $? between them, like a terminal."""
    script = ["__s=0"]
    for i, cmd in enumerate(cmds):
        script.append(f'echo "@@@MARK{i}@@@"; (exit $__s); {{ {cmd}\n}} 2>&1; __s=$?')
    script.append('echo "@@@MARKEND@@@"')
    try:
        r = subprocess.run(["bash", "-c", "\n".join(script)], cwd=cwd, env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=timeout)
        raw = r.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as e:
        raw = (e.stdout or b"").decode("utf-8", "replace") + "\n<<the command took too long and was stopped>>"
    outs = []
    for i in range(len(cmds)):
        a = raw.find(f"@@@MARK{i}@@@\n")
        nxt = f"@@@MARK{i + 1}@@@\n" if i + 1 < len(cmds) else "@@@MARKEND@@@"
        b = raw.find(nxt)
        if a < 0:
            outs.append("<<not run: an earlier command did not finish>>")
        elif b < 0:
            outs.append(raw[a + len(f"@@@MARK{i}@@@\n"):])
        else:
            outs.append(raw[a + len(f"@@@MARK{i}@@@\n"):b])
    return outs


def stop(procs):
    for p in procs:
        try:
            os.killpg(p.pid, signal.SIGINT)
        except ProcessLookupError:
            pass
    t0 = time.time()
    for p in procs:
        try:
            p.wait(timeout=max(0.1, 5 - (time.time() - t0)))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def run_task(task, cwd, env):
    """Returns list of (cmd, expected, actual) for the steps that are compared."""
    results, pending, procs = [], [], []

    def flush():
        if pending:
            outs = run_cmds([s["cmd"] for s in pending], cwd, env, timeout=180)
            for s, o in zip(pending, outs):
                results.append((s["cmd"], s["out"], o))
            pending.clear()
    try:
        for s in task["steps"]:
            if s.get("bg"):
                flush()
                log = open(os.path.join(cwd, f".checker-bg{len(procs)}.log"), "w")
                p = subprocess.Popen(["bash", "-c", "exec " + s["cmd"]], cwd=cwd, env=env, stdout=log,
                                     stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
                procs.append(p)
                t0 = time.time()
                if s.get("port"):
                    while not port_open(s["port"]) and time.time() - t0 < 90 and p.poll() is None:
                        time.sleep(0.2)
                    if not port_open(s["port"]):
                        log.flush()
                        results.append((s["cmd"], f"(a server listening on port {s['port']})",
                                        open(log.name).read() + f"\n<<nothing is listening on port {s['port']}>>"))
                        return results
                else:
                    time.sleep(s.get("wait", 2))
                continue
            pending.append(s)
        flush()
    finally:
        stop(procs)
    return results


HINTS = [
    ("Permission denied", "the script isn't executable: chmod u+x <file>, then commit again"),
    ("command not found", "to run a file from this folder, start with ./ (and check the spelling)"),
    ("go.mod file not found", "no module here: run go mod init <folder name> in the project folder"),
    ("cannot find main module", "no module here: run go mod init <folder name> in the project folder"),
    ("directory not found", "the task folder or file name doesn't match the Repo block of the task"),
    ("no Go files in", "the folder exists but has no .go file: check the file name in the Repo block"),
    ("undefined:", "a name Go doesn't know: a typo, a missing capital letter, or a missing import"),
    ("declared and not used", "a variable you never use: remove it or use it"),
    ("imported and not used", "an import you never use: remove it"),
    ("syntax error", "read the line:column in the message; often a { on the wrong line or a missing )"),
    ("panic:", "the program crashed: read the first line of the panic and the line number below it"),
    ("not listening on port", "the server didn't start: run it yourself and read its error"),
]


def first_diff(exp, act):
    e, a = exp.split("\n"), act.split("\n")
    if e and e[-1] == "" and a and a[-1] == "":
        e, a = e[:-1], a[:-1]
    out = []
    for line in difflib.unified_diff(e, a, "expected", "yours", lineterm="", n=1):
        if line.startswith(("---", "+++")):
            continue
        out.append(line)
        if len(out) >= 14:
            out.append("...")
            break
    return out


def show(s):
    return s.replace(" ", "·") if s.strip() == "" or s != s.rstrip() else s


def progress_code(ok):
    """gtf:slug=0-3,5;slug2=1  (task numbers that passed, as ranges)"""
    parts = []
    for slug, nums in ok.items():
        nums = sorted(set(nums))
        if not nums:
            continue
        rng, start, prev = [], nums[0], nums[0]
        for n in nums[1:] + [None]:
            if n is not None and n == prev + 1:
                prev = n
                continue
            rng.append(str(start) if start == prev else f"{start}-{prev}")
            if n is not None:
                start = prev = n
        parts.append(f"{slug}=" + ",".join(rng))
    return "gtf:" + ";".join(parts) if parts else ""


def main(argv):
    verbose = "-v" in argv
    args = [a for a in argv if not a.startswith("-")]
    summary = None
    if "--summary" in argv:
        i = argv.index("--summary")
        summary = argv[i + 1] if i + 1 < len(argv) else None
        args = [a for a in args if a != summary]
    root = os.getcwd()
    folders = [p for p in DATA["pages"] if (not args or p["dir"] in args) and os.path.isdir(os.path.join(root, p["dir"]))]
    if not folders:
        print("No project folder found here. Run this from the root of your repository, e.g.:")
        print("  python3 checker/check.py hello_world")
        return 0
    env = dict(os.environ)
    env.update({"GOFLAGS": "-count=1", "TERM": "dumb", "NO_COLOR": "1", "LC_ALL": "C.UTF-8"})
    failed = 0
    rows = []
    ok_tasks = {}
    tmp = tempfile.mkdtemp(prefix="gtf-check-")
    try:
        for page in folders:
            print(c("1", f"\n{page['dir']}  ({page['title']})"))
            work = os.path.join(tmp, page["slug"], page["dir"])
            shutil.copytree(os.path.join(root, page["dir"]), work, symlinks=True,
                            ignore=shutil.ignore_patterns(".git"))
            for g in page.get("generated", []):
                gp = os.path.join(work, g)
                if os.path.isdir(gp) and not os.path.islink(gp):
                    shutil.rmtree(gp, ignore_errors=True)
                elif os.path.lexists(gp):
                    os.remove(gp)
            if os.path.exists(os.path.join(work, "go.mod")):
                # fetch the Go version your go.mod asks for, and its modules, before anything is compared
                subprocess.run("go version && go mod download", shell=True, cwd=work, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600)
            counts = {"ok": 0, "fail": 0, "todo": 0, "manual": 0}
            for t in page["tasks"]:
                label = f"{t['n']}. {t['title']}" + (" (advanced)" if t.get("adv") else "")
                missing = [f for f in t["files"] if not os.path.exists(os.path.join(work, f))]
                if missing:
                    counts["todo"] += 1
                    print(f"  {c('2', '-      ')} {label}  " + c("2", f"(missing {', '.join(missing[:2])})"))
                    continue
                if not t["auto"]:
                    counts["manual"] += 1
                    print(f"  {c('33', 'manual ')} {label}  " + c("2", f"({t['why']})"))
                    continue
                res = run_task(t, work, env)
                bad = [(cmd, e, normalize(a, work, page["dir"])) for cmd, e, a in res if normalize(e, None, page["dir"]) != normalize(a, work, page["dir"])]
                if not bad:
                    ok_tasks.setdefault(page["slug"], []).append(t["n"])
                    counts["ok"] += 1
                    print(f"  {c('32', 'OK     ')} {label}")
                    continue
                counts["fail"] += 1
                failed += 1
                print(f"  {c('31', 'FAIL   ')} {label}")
                cmd, e, a = bad[0]
                print(c("2", f"           $ {cmd}"))
                if verbose:
                    print(c("2", "           expected:"))
                    print("\n".join("             " + show(l) for l in e.split("\n")))
                    print(c("2", "           yours:"))
                    print("\n".join("             " + show(l) for l in a.split("\n")))
                else:
                    for line in first_diff(normalize(e, None, page["dir"]), a):
                        col = "31" if line.startswith("+") else "32" if line.startswith("-") else "2"
                        print("           " + c(col, show(line)))
                    print(c("2", "           (- expected, + yours; · = a space. Add -v to see everything.)"))
                for needle, hint in HINTS:
                    if needle in a and needle not in e:
                        print(c("36", f"           hint: {hint}"))
                        break
            rows.append((page, counts))
            print(c("2", f"  {counts['ok']} OK, {counts['fail']} failing, {counts['todo']} not started, {counts['manual']} to check by hand"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    code = progress_code(ok_tasks)
    if code:
        print(c("1", "\nProgress code") + " (copy the whole line, then paste it on the site's home page, in Import from the checker):")
        print(code)
    if summary:
        with open(summary, "a") as f:
            f.write("## Task checker\n\n| Folder | OK | Failing | Not started | By hand |\n|---|---|---|---|---|\n")
            for page, k in rows:
                f.write(f"| `{page['dir']}` | {k['ok']} | {k['fail']} | {k['todo']} | {k['manual']} |\n")
            if code:
                f.write(f"\nProgress code for the site (home page, Import from the checker):\n\n```\n{code}\n```\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
