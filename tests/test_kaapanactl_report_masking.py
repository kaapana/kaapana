"""kaapanactl report masks secret values, in the terminal and in the report file."""

import os
import re
import select
import subprocess
from pathlib import Path

KAAPANACTL = Path(__file__).resolve().parents[1] / "kaapanactl.sh"

# Lines as kubectl describe pods prints them; every value with "fake" is secret.
DESCRIBE_PODS = """\
    Args:
      --use-token
      --db-password
      fake-arg-pw
      --authentication-token-webhook
    State:          Running
    Environment:
      POSTGRES_PASSWORD:       fake-pg-pw
      MINIO_ACCESS_KEY:        fake access key
      API_KEYS:                fake-keys
      PRIVATE_KEY:             -----BEGIN fake-----
                               fake-key-body
                               -----END fake-----
      OIDC_CLIENT_SECRET:      <set to the key 'secret' in secret 'oidc'>  Optional: false
      ADMIN_TOKEN:             <set to the key 'token' of config map 'c'>  Optional: false
      DATABASE_URL:            postgresql://kaapana:fake/url-pw@postgres:5432/db
      PUBLIC_URL:              https://user@example.org:8443/path
      KEYCLOAK_URL:            http://keycloak-service.admin.svc:80
      SERVICES_NAMESPACE:      services
    Image:          registry.example/kaapana/token-service:0.7.0
  Warning  FailedMount  kubelet  volume "x-token" : secret "x" not found
"""

JOURNAL = """\
Dec 11 host sudo[1]: u : COMMAND=./kaapanactl.sh deploy -u robot -p fake-short-pw
Dec 11 host sudo[2]: u : COMMAND=./tool --password fake-flag-pw --secret=fake-eq-pw
Dec 11 host app[3]: {"user": "kaapana", "password": "fake-json-pw"}
Dec 11 host app[4]: {\\"user\\": \\"kaapana\\", \\"password\\": \\"fake-esc-pw\\"}
Dec 11 host app[5]: login failed, token: fake-word-pw, retrying in 5s
"""

EXPECTED = """\
    Args:
      --use-token
      --db-password
      <masked>
      --authentication-token-webhook
    State:          Running
    Environment:
      POSTGRES_PASSWORD:       <masked>
      MINIO_ACCESS_KEY:        <masked>
      API_KEYS:                <masked>
      PRIVATE_KEY:             <masked>
      OIDC_CLIENT_SECRET:      <set to the key 'secret' in secret 'oidc'>  Optional: false
      ADMIN_TOKEN:             <set to the key 'token' of config map 'c'>  Optional: false
      DATABASE_URL:            postgresql://kaapana:<masked>@postgres:5432/db
      PUBLIC_URL:              https://user@example.org:8443/path
      KEYCLOAK_URL:            http://keycloak-service.admin.svc:80
      SERVICES_NAMESPACE:      services
    Image:          registry.example/kaapana/token-service:0.7.0
  Warning  FailedMount  kubelet  volume "x-token" : secret "x" not found
Dec 11 host sudo[1]: u : COMMAND=./kaapanactl.sh deploy -u robot -p <masked>
Dec 11 host sudo[2]: u : COMMAND=./tool --password <masked> --secret=<masked>
Dec 11 host app[3]: {"user": "kaapana", "password": <masked>
Dec 11 host app[4]: {\\"user\\": \\"kaapana\\", \\"password\\": <masked>
Dec 11 host app[5]: login failed, token: <masked> retrying in 5s
"""

# Lines of the describe excerpt that hold no secret and must come out unchanged.
KEPT = [line for line in DESCRIBE_PODS.splitlines() if "fake" not in line]


def mask_secrets_function():
    # kaapanactl.sh runs main on load, so only the functions under test are sourced.
    return re.search(r"^function mask_secrets \{.*?^\}", KAAPANACTL.read_text(), re.S | re.M).group(0)


def test_secret_values_are_masked_and_other_lines_kept():
    result = subprocess.run(
        ["bash", "-c", mask_secrets_function() + "\nmask_secrets"],
        input=DESCRIBE_PODS + JOURNAL,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "fake" not in result.stdout
    assert result.stdout == EXPECTED


def test_masked_lines_reach_the_output_before_the_input_ends():
    process = subprocess.Popen(
        ["bash", "-c", mask_secrets_function() + "\nmask_secrets"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        process.stdin.write("SECRET_KEY=fake-eq-pw\n")
        process.stdin.flush()
        ready, _, _ = select.select([process.stdout], [], [], 10)
        assert ready, "mask_secrets holds back a complete line"
        assert process.stdout.readline() == "SECRET_KEY=<masked>\n"
    finally:
        process.kill()
        process.wait()


def write_stub(directory, name, body):
    (directory / name).write_text("#!/bin/bash\n" + body)
    (directory / name).chmod(0o755)


def run_report(tmp_path, ping=""):
    functions = re.findall(
        r"^function (?:mask_secrets|create_report) \{.*?^\}",
        KAAPANACTL.read_text(),
        re.S | re.M,
    )
    assert len(functions) == 2 and '--- "END"' in functions[1]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "describe_pods").write_text(DESCRIBE_PODS)
    (tmp_path / "journal").write_text(JOURNAL)
    write_stub(
        bin_dir,
        "microk8s.kubectl",
        'case "$*" in\n'
        f'  "describe pods -A") cat {tmp_path / "describe_pods"} ;;\n'
        '  "describe node") echo "kubectl error token: fake-stderr" >&2 ;;\n'
        "esac\n",
    )
    write_stub(bin_dir, "journalctl", f"cat {tmp_path / 'journal'}\n")
    # Prints its arguments, as a failing login would show them.
    write_stub(bin_dir, "helm", 'echo "helm $*"\n')
    write_stub(bin_dir, "ping", ping)
    for name in [
        "uptime",
        "free",
        "openssl",
        "systemd",
        "lsmod",
        "df",
        "snap",
        "lshw",
        "modinfo",
        "nvidia-smi",
    ]:
        write_stub(bin_dir, name, "")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HELM_EXECUTABLE": str(bin_dir / "helm"),
        "CONTAINER_REGISTRY_URL": "registry.example",
        "CONTAINER_REGISTRY_USERNAME": "robot",
        "CONTAINER_REGISTRY_PASSWORD": "fake-registry-pw",
    }
    result = subprocess.run(
        ["bash", "-c", "\n".join(functions) + "\ncheck_system() { :; }\ncreate_report"],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        # A Ctrl-C sent to the report's process group stays away from pytest.
        start_new_session=True,
    )
    reports = list(tmp_path.glob("kaapana-report-*.log"))
    assert len(reports) == 1, result.stdout + result.stderr
    return result, reports[0].read_text()


def test_report_file_and_terminal_hold_no_secret(tmp_path):
    result, report = run_report(tmp_path)
    for output in [report, result.stdout, result.stderr]:
        assert "fake" not in output
    for output in [report, result.stdout]:
        assert [line for line in KEPT if line not in output.splitlines()] == []
        assert "kubectl error token: <masked>" in output
        assert "helm registry login -u robot -p <masked> registry.example" in output
    assert report.index("k8s Describe Pods") < report.index("POSTGRES_PASSWORD")


def test_ctrl_c_on_one_step_keeps_the_rest_of_the_report(tmp_path):
    # Ctrl-C reaches the whole process group; ping prints its summary and ends normally.
    ping = "trap 'echo ping-summary; exit 0' INT\nkill -INT 0\nsleep 5\n"
    result, report = run_report(tmp_path, ping)
    assert "ping-summary" in report
    assert "POSTGRES_PASSWORD:       <masked>" in report, result.stdout + result.stderr
    assert "\nEND\n" in report
