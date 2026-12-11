"""
Stand-in for bsub, bjobs, bkill, bqueues and apptainer in tests, selected by the first argument.

Jobs really run, in the background on this machine. State lives in $FAKE_LSF_DIR:
<id>.json (submission), <id>.pid, <id>.started, <id>.rc, <id>.killed and calls.log.
FAKE_LSF_PEND_S keeps a job pending, FAKE_LSF_RUNLIMIT_S ends it like LSF's run limit,
FAKE_LSF_QUEUES lists the queues that exist, bkill -J <name> 0 kills every unfinished job of that name. Like Apptainer, the fake ignores the image's WORKDIR: with
--containall and without --pwd, the command starts in an empty home directory; --pwd paths below a bind
target map to its source. Like LSF, a job with -gpu gets CUDA_VISIBLE_DEVICES; like Apptainer, the fake
passes APPTAINERENV_<name> into the container as <name>, also with --cleanenv.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STATE = Path(os.environ.get("FAKE_LSF_DIR", "/nonexistent"))
ESUB_MESSAGE = (
    " | Your submission doesn't seem to contain a memory         |\n"
    " | reservation.                                             |\n"
    "Request aborted by esub. Job not submitted."
)


def log_call(name, args):
    with (STATE / "calls.log").open("a") as handle:
        handle.write(json.dumps([name, *args]) + "\n")


def queues():
    return os.environ.get("FAKE_LSF_QUEUES", "short,gpu").split(",")


def bsub(args):
    options, rest = {}, list(args)
    while rest and rest[0].startswith("-"):
        options[rest[0]] = rest[1]
        rest = rest[2:]
    if not any(value.startswith("rusage[mem=") for value in [options.get("-R", "")]):
        print(ESUB_MESSAGE, file=sys.stderr)
        return 255
    if options.get("-q") not in queues():
        print(f"{options.get('-q')}: No such queue. Job not submitted.", file=sys.stderr)
        return 255
    counter = STATE / "counter"
    job_id = int(counter.read_text()) + 1 if counter.exists() else 1000
    counter.write_text(str(job_id))
    (STATE / f"{job_id}.json").write_text(json.dumps({"options": options, "command": rest}))
    subprocess.Popen(
        [sys.executable, __file__, "_run", str(job_id)],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=os.environ.copy(),
    )
    print(f"Job <{job_id}> is submitted to queue <{options['-q']}>.")
    return 0


def run(job_id):
    job = json.loads((STATE / f"{job_id}.json").read_text())
    time.sleep(float(os.environ.get("FAKE_LSF_PEND_S", "0")))
    if (STATE / f"{job_id}.killed").exists():
        (STATE / f"{job_id}.rc").write_text("130")
        return
    out = Path(job["options"]["-o"])
    environment = os.environ.copy()
    if "-gpu" in job["options"]:
        environment["CUDA_VISIBLE_DEVICES"] = "0"
    with out.open("a") as handle:
        child = subprocess.Popen(
            job["command"], stdout=handle, stderr=subprocess.STDOUT, start_new_session=True, env=environment
        )
        (STATE / f"{job_id}.pid").write_text(str(child.pid))
        (STATE / f"{job_id}.started").touch()
        limit = os.environ.get("FAKE_LSF_RUNLIMIT_S")
        try:
            rc = child.wait(timeout=float(limit) if limit else None)
        except subprocess.TimeoutExpired:
            (STATE / f"{job_id}.runlimit").touch()
            os.killpg(child.pid, signal.SIGKILL)
            rc = child.wait()
        handle.write("\nThe output (if any) is above this job summary.\n")
    (STATE / f"{job_id}.rc").write_text(str(rc if rc >= 0 else 128 - rc))


def bjobs(args):
    job_ids = [arg for arg in args if arg.isdigit()]
    found = 0
    for job_id in job_ids:
        if not (STATE / f"{job_id}.json").exists():
            print(f"Job <{job_id}> is not found", file=sys.stderr)
            continue
        found += 1
        queue = json.loads((STATE / f"{job_id}.json").read_text())["options"].get("-q", "-")
        rc_file = STATE / f"{job_id}.rc"
        if (STATE / f"{job_id}.killed").exists() and rc_file.exists():
            fields = f"EXIT|{rc_file.read_text()}|TERM_OWNER: job killed by owner|-|-"
        elif (STATE / f"{job_id}.runlimit").exists() and rc_file.exists():
            fields = f"EXIT|{rc_file.read_text()}|TERM_RUNLIMIT: job killed after reaching LSF run time limit|-|-"
        elif rc_file.exists():
            rc = int(rc_file.read_text())
            fields = "DONE|-|-|-|-" if rc == 0 else f"EXIT|{rc}|-|-|-"
        elif (STATE / f"{job_id}.started").exists():
            fields = "RUN|-|-|-|fakenode01"
        else:
            fields = "PEND|-|-|New job is waiting for scheduling;|-"
        print(f"{job_id}|{fields}|{queue}")
    return 0 if found else 255


def bkill(args):
    if "-J" in args:
        name = args[args.index("-J") + 1]
        matching = sorted(
            path.stem
            for path in STATE.glob("*.json")
            if json.loads(path.read_text())["options"].get("-J") == name and not (STATE / f"{path.stem}.rc").exists()
        )
        if not matching:
            print(f"Job <{name}>: No matching job found", file=sys.stderr)
            return 255
        return max(bkill([job_id]) for job_id in matching)
    job_id = args[-1]
    if not (STATE / f"{job_id}.json").exists():
        print(f"Job <{job_id}>: No matching job found", file=sys.stderr)
        return 255
    if (STATE / f"{job_id}.rc").exists():
        print(f"Job <{job_id}>: Job has already finished", file=sys.stderr)
        return 255
    (STATE / f"{job_id}.killed").touch()
    pid_file = STATE / f"{job_id}.pid"
    if pid_file.exists():
        try:
            os.killpg(int(pid_file.read_text()), signal.SIGTERM)
        except ProcessLookupError:
            pass
    print(f"Job <{job_id}> is being terminated")
    return 0


def bqueues(args):
    names = [a for a in args if not a.startswith("-")]
    missing = [name for name in names if name not in queues()]
    if missing:
        print(f"{missing[0]}: No such queue", file=sys.stderr)
        return 255
    for name in names:
        print(f"{name} 60 Open:Active - - - - 0 0 0 0")
    return 0


def apptainer_build(args):
    rest = list(args)
    squashfs = None
    while rest and rest[0].startswith("--"):
        if rest.pop(0) == "--mksquashfs-args":
            squashfs = rest.pop(0)
    target, source = rest
    if not source.startswith("docker://") or "@sha256:" not in source:
        print(f"FATAL:   Unable to handle {source} uri", file=sys.stderr)
        return 255
    print(f"INFO:    Creating SIF file... (mksquashfs {squashfs})", file=sys.stderr)
    with open(os.path.join(STATE, "builds.log"), "a") as log:
        log.write(source + "\n")
    with open(target, "w") as sif:
        sif.write(source)
    return 0


def apptainer(args):
    if args[0] == "build":
        return apptainer_build(args[1:])
    mode, rest = args[0], list(args[1:])
    env_file, binds, flags, pwd = None, [], [], None
    while rest and rest[0].startswith("--"):
        flag = rest.pop(0)
        if flag == "--env-file":
            env_file = rest.pop(0)
        elif flag == "--pwd":
            pwd = rest.pop(0)
        elif flag == "--bind":
            binds.append(rest.pop(0).split(":"))
        elif flag == "--network":
            flags.append(f"--network={rest.pop(0)}")
        else:
            flags.append(flag)
    image, command = rest[0], rest[1:]
    if image.endswith(".sif") and os.path.isfile(image):
        with open(image) as sif:
            image = sif.read()
    if not image.startswith("docker://") or "@sha256:" not in image:
        print(f"FATAL:   Unable to handle {image} uri", file=sys.stderr)
        return 255
    if mode == "run" and not command:
        command = ["echo", "default runscript"]
    for source, target, *_ in sorted(binds, key=lambda b: len(b[1]), reverse=True):
        command = [part.replace(target, source) for part in command]
        if pwd and (pwd == target or pwd.startswith(target + "/")):
            pwd = source + pwd[len(target) :]
    if pwd and not os.path.isdir(pwd):
        print(f"FATAL:   could not change to working directory {pwd}", file=sys.stderr)
        return 255
    if pwd is None and "--containall" in flags:
        pwd = tempfile.mkdtemp(prefix="home-", dir=STATE)
    print("INFO:    Using cached SIF image", file=sys.stderr)
    script = 'set -a; [ -n "$0" ] && . "$0"; set +a; exec "$@"'
    environment = {"PATH": os.environ["PATH"]} if "--cleanenv" in flags else os.environ.copy()
    for name, value in os.environ.items():
        if name.startswith("APPTAINERENV_"):
            environment[name[len("APPTAINERENV_") :]] = value
    return subprocess.call(["sh", "-c", script, env_file or "", *command], env=environment, cwd=pwd)


COMMANDS = {"bsub": bsub, "bjobs": bjobs, "bkill": bkill, "bqueues": bqueues, "apptainer": apptainer}


def main():
    name, args = sys.argv[1], sys.argv[2:]
    if name == "_run":
        run(args[0])
        return 0
    log_call(name, args)
    return COMMANDS[name](args)


if __name__ == "__main__":
    sys.exit(main())
