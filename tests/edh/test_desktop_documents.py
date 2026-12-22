"""The PAI desktop SSM documents (edh-on-aws/desktop): rendering, revisions, size gates, parameter and site
validation, the rules that keep the documents a safe privilege boundary, shell syntax, and the behaviour of the
embedded Python helper (run against a scratch folder; nothing here touches AWS, SSM or the machine's state).
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DESKTOP = REPO / "edh-on-aws" / "desktop"
SPEC = importlib.util.spec_from_file_location("pai_desktop_render", DESKTOP / "render.py")
render = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(render)

EXAMPLE = json.loads((DESKTOP / "site.example.json").read_text())
USER_DOCS = ("setup", "addon-ros2", "addon-docker", "addon-isaaclab-image", "status", "cancel", "logs")
IMAGE_DOCS = ("image-prepare", "image-generalize")
SETUP_STAGES = ("base", "isaacsim", "isaaclab", "containers", "pai")


@pytest.fixture(scope="module")
def rendered():
    return render.render(EXAMPLE)


def site(**changes):
    data = json.loads(json.dumps(EXAMPLE))
    for dotted, value in changes.items():
        node = data
        *parents, last = dotted.split("__")
        for part in parents:
            node = node.setdefault(part, {})
        if value is None:
            node.pop(last, None)
        else:
            node[last] = value
    return data


def sources():
    return {p.relative_to(DESKTOP).as_posix(): p.read_text() for p in sorted(DESKTOP.rglob("*"))
            if p.is_file() and p.suffix in (".sh", ".py") and "build" not in p.parts and p.name != "render.py"}


def shell_sources():
    return {k: v for k, v in sources().items() if k.endswith(".sh")}


def without_heredocs(text):
    """Shell text without here-document bodies (content that a step writes, for example user-run launchers)."""
    out, delimiter = [], None
    for line in text.splitlines():
        if delimiter:
            if line.strip() == delimiter:
                delimiter = None
            continue
        match = re.search(r"<<-?\s*'?([A-Z_]+)'?", line)
        if match and "<<<" not in line:
            delimiter = match.group(1)
        out.append(line)
    return "\n".join(out)


def code_lines(text):
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


# ------------------------------------------------------------------------------------------------ rendering

def test_every_document_renders_as_a_schema_2_2_command_document(rendered):
    assert set(rendered.content) == set(USER_DOCS) | set(IMAGE_DOCS) | {"runtime"}
    for key, content in rendered.content.items():
        doc = json.loads(content)
        assert doc["schemaVersion"] == "2.2" and set(doc) <= {"schemaVersion", "description", "parameters", "mainSteps"}
        steps = doc["mainSteps"]
        for index, step in enumerate(steps):
            assert step["action"] == "aws:runShellScript"
            assert step["precondition"] == {"StringEquals": ["platformType", "Linux"]}
            inputs = step["inputs"]
            assert re.fullmatch(r"[0-9]+", inputs["timeoutSeconds"]) and 30 <= int(inputs["timeoutSeconds"]) <= 14400
            assert len(inputs["runCommand"]) == (2 if key == "runtime" else 1)
            assert inputs.get("finallyStep", False) == (index == len(steps) - 1 and len(steps) > 1)
            assert inputs.get("onFailure") in (None, "exit")
        if key != "runtime":
            assert all(s["inputs"]["runCommand"][0].startswith("#!/bin/bash\n") for s in steps)


def test_the_setup_document_has_the_designed_steps_order_and_timeouts(rendered):
    steps = json.loads(rendered.content["setup"])["mainSteps"]
    assert [s["name"].replace("_", "-") for s in steps] == ["s00-prepare", "s10-preflight", "s20-base", "s25-owner", "s30-isaacsim",
                                          "s40-isaaclab", "s50-containers", "s60-pai", "s70-owner-trees", "s90-verify", "s99-finish"]
    timeouts = {s["name"].replace("_", "-"): int(s["inputs"]["timeoutSeconds"]) for s in steps}
    assert timeouts["s00-prepare"] == 2100 and timeouts["s10-preflight"] == 3600 and timeouts["s99-finish"] == 300
    exit_on_failure = {s["name"].replace("_", "-") for s in steps if s["inputs"].get("onFailure") == "exit"}
    assert exit_on_failure == {"s00-prepare", "s10-preflight", "s20-base", "s25-owner"}
    for key in ("addon-ros2", "addon-docker", "addon-isaaclab-image"):
        names = [s["name"].replace("_", "-") for s in json.loads(rendered.content[key])["mainSteps"]]
        assert names[0] == "s00-prepare" and names[1] == "s10-check" and names[-1] == "s99-finish" and len(names) == 4


def test_document_names_come_from_the_prefix_and_follow_ssm_rules(rendered):
    for key, info in rendered.manifest["documents"].items():
        assert info["name"] == EXAMPLE["document_prefix"] + key
        assert re.fullmatch(r"[a-zA-Z0-9_.-]{3,128}", info["name"]) and not re.match(r"(?i)aws|amazon|amzn", info["name"])
    with pytest.raises(render.RenderError, match="may not start with aws"):
        render.render(site(document_prefix="aws-pai-"))


def test_every_document_fits_the_size_gates(rendered):
    for key, content in rendered.content.items():
        assert len(content.encode()) <= render.SIZE_LIMIT, key
        assert render.escaped_size(content) <= render.SSM_LIMIT, key
        info = rendered.manifest["documents"][key]
        assert info["size"] == len(content.encode()) and info["sha256"] == hashlib.sha256(content.encode()).hexdigest()
    assert len(rendered.content["setup"]) < render.SIZE_LIMIT - 6500, "keep room for growth in the setup document"


def test_the_size_gate_and_the_placeholder_gates_refuse(rendered):
    obj = json.loads(rendered.content["status"])
    with pytest.raises(render.RenderError, match="gate"):
        render.check_document("x", json.dumps(obj) + " " * render.SIZE_LIMIT)
    bad = json.loads(rendered.content["cancel"])
    bad["mainSteps"][0]["inputs"]["runCommand"][0] += "\necho {{ RunId }}\n"
    with pytest.raises(render.RenderError, match="parameter substitution"):
        render.check_document("x", json.dumps(bad))
    bad = json.loads(rendered.content["cancel"])
    bad["mainSteps"][0]["inputs"]["runCommand"][0] += "\nset -eux\n"
    with pytest.raises(render.RenderError, match="xtrace"):
        render.check_document("x", json.dumps(bad))
    bad = json.loads(rendered.content["cancel"])
    bad["mainSteps"][0]["inputs"]["runCommand"][0] = "echo no shebang\n"
    with pytest.raises(render.RenderError, match="bin/bash"):
        render.check_document("x", json.dumps(bad))
    assert render.escaped_size("a<b>&") == 5 + 15


def test_no_placeholders_xtrace_or_reserved_delimiters_anywhere(rendered):
    for key, content in rendered.content.items():
        assert "{{" not in content and "@@" not in content, key
        for step in json.loads(content)["mainSteps"]:
            for script in step["inputs"]["runCommand"]:
                assert not render.XTRACE_RE.search(script), (key, step["name"])
    for name, text in {**sources(), "catalog.json": (DESKTOP / "catalog.json").read_text(),
                       "versions.env": (DESKTOP / "versions.env").read_text()}.items():
        assert "{{" not in text and "@@" not in text, name
        assert not re.search(r"\\u00(3c|3e|26)", text), name
        assert render.BLOCK_DELIM not in text and render.HELPER_DELIM not in text, name
        assert text.isascii(), name


def test_render_cli_writes_documents_manifest_and_review_files(tmp_path):
    env = {"PATH": os.environ["PATH"]}
    result = subprocess.run([sys.executable, "-I", str(DESKTOP / "render.py"), "--example", "--out", str(tmp_path)],
                            capture_output=True, text=True, env=env, cwd=tmp_path, timeout=120)
    assert result.returncode == 0, result.stderr
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    for key, info in manifest["documents"].items():
        assert (tmp_path / info["file"]).read_text() == render.render(EXAMPLE).content[key]
    assert (tmp_path / "review" / "runtime.sh").is_file() and (tmp_path / "review" / "setup" / "s20-base.sh").is_file()
    (tmp_path / "documents" / "retired.json").write_text("{}")
    subprocess.run([sys.executable, "-I", str(DESKTOP / "render.py"), "--example", "--out", str(tmp_path)],
                   check=True, capture_output=True, env=env, timeout=120)
    assert not (tmp_path / "documents" / "retired.json").exists()
    check = tmp_path / "check"
    result = subprocess.run([sys.executable, "-I", str(DESKTOP / "render.py"), "--example", "--check", "--out", str(check)],
                            capture_output=True, text=True, env=env, timeout=120)
    assert result.returncode == 0 and not check.exists() and "nothing written" in result.stdout
    bad = tmp_path / "bad-site.json"
    bad.write_text(json.dumps(site(cluster_id="not a cluster")))
    result = subprocess.run([sys.executable, "-I", str(DESKTOP / "render.py"), "--site", str(bad), "--check"],
                            capture_output=True, text=True, env=env, timeout=120)
    assert result.returncode == 2 and "cluster_id" in result.stderr


def test_the_build_folder_is_git_ignored():
    result = subprocess.run(["git", "-C", str(REPO), "check-ignore", "-q", "edh-on-aws/desktop/build/manifest.json"])
    assert result.returncode == 0


# ------------------------------------------------------------------------------------------------ the runtime library

def test_the_first_step_uses_the_runtime_library_only_with_its_pinned_sha256(rendered):
    library = json.loads(rendered.content["runtime"])
    step = library["mainSteps"][0]["inputs"]["runCommand"]
    assert step[0] == "exit 0" and step[1] == rendered.library
    digest = hashlib.sha256(rendered.library.encode()).hexdigest()
    assert rendered.manifest["documents"]["runtime"]["library_sha256"] == digest
    for key in ("setup", "addon-ros2", "addon-docker", "addon-isaaclab-image", "image-prepare"):
        first = rendered.scripts[(key, "s00-prepare")]
        assert f"--name '{EXAMPLE['document_prefix']}runtime'" in first and "aws ssm get-document" in first
        assert f"!= '{digest}  -' ]]" in first and "exit 69" in first
        assert first.index(f"'{digest}  -'") < first.index('eval "$PAI_RUNTIME"')
        assert first.count("--noproxy '*'") == 2 and "169.254.169.254" in first
    assert "runtime" not in rendered.manifest["user_documents"]


def test_later_steps_load_content_named_runtime_files_and_finish_refuses_quietly(rendered):
    lib_rev = rendered.manifest["documents"]["runtime"]["doc_rev"]
    for (key, step), script in rendered.scripts.items():
        if key in ("status", "cancel", "logs", "image-generalize") or step == "s00-prepare":
            continue
        assert f"/var/lib/pai-desktop/lib" in script and f"{lib_rev}.sh" in script
        assert f"{render.sha16(rendered.blocks[key])}.sh" in script
        if step == "s99-finish":
            refusal = re.search(r"echo '(\{.*\})'; exit 0", script).group(1)
            assert json.loads(refusal)["result"] == "refused"
        else:
            assert "exit 69" in script


def test_one_step_documents_carry_their_runtime_inline(rendered):
    for key in ("status", "cancel", "logs", "image-generalize"):
        script = rendered.scripts[(key, json.loads(rendered.content[key])["mainSteps"][0]["name"])]
        assert "aws ssm get-document" not in script and "PAI_PY_SRC" in script and "set -Eeuo pipefail" in script


def test_the_embedded_python_compiles(rendered):
    src = render.Sources()
    compile(src.helper(list(render.HELPER_PARTS)), "helper", "exec")
    for parts in (["status"], ["ops"], []):
        compile(src.helper(parts), "helper", "exec")
    helper = re.search(r"<<'PAI_PY_EOF' \|\| true\n(.*)PAI_PY_EOF\n", rendered.library, re.S).group(1)
    compile(helper, "library helper", "exec")


# ------------------------------------------------------------------------------------------------ revisions

def copy_sources(tmp_path):
    root = tmp_path / "desktop"
    shutil.copytree(DESKTOP, root, ignore=shutil.ignore_patterns("build", "__pycache__"))
    return root


def edit(root, name, old, new):
    path = root / name
    text = path.read_text()
    assert old in text, (name, old)
    path.write_text(text.replace(old, new, 1))


def revisions(result):
    return {**result.manifest["stages"], **{f"addon:{k}": v for k, v in result.manifest["addons"].items()}}


def test_site_values_of_location_and_settings_change_no_revision():
    base = render.render(EXAMPLE)
    other = render.render(site(isaacsim_archive_mirror_s3_uri="s3://example-bucket/isaac-sim/archive.zip",
                               edh__endpoint="https://edh2.example.com", subordinate_ids__base=2097152,
                               cluster_id="edh-other", settings_parameter="/team/edh/desktop-software"))
    assert revisions(other) == revisions(base)
    assert other.manifest["setup_revision"] == base.manifest["setup_revision"]
    assert other.content["setup"] != base.content["setup"]


def test_content_site_values_change_only_their_stage():
    base = revisions(render.render(EXAMPLE))
    commit = revisions(render.render(site(pai_cli__commit="f" * 40)))
    assert {k for k in base if base[k] != commit[k]} == {"pai"}
    # A private fork's source archive (location and digest) is content of the pai stage too.
    fork = site(pai_cli__artifact_s3_uri="s3://example-pai-artifacts/pai-cli/source.tar.gz", pai_cli__artifact_sha256="a" * 64)
    archive = revisions(render.render(fork))
    assert {k for k in base if base[k] != archive[k]} == {"pai"}
    digest = revisions(render.render({**fork, "pai_cli": {**fork["pai_cli"], "artifact_sha256": "b" * 64}}))
    assert {k for k in archive if archive[k] != digest[k]} == {"pai"}
    image = revisions(render.render(site(isaac_lab_image__repository="physical-ai/isaaclab",
                                         isaac_lab_image__tag="v3-example")))
    assert {k for k in base if base[k] != image[k]} == {"addon:isaaclab-image"}


@pytest.mark.parametrize("name,old,new,changed", [
    ("stages/30-isaacsim.sh", "# s30-isaacsim (revision)", "# s30-isaacsim (revision, reworded)", set()),
    ("versions.env", "ISAAC_LAB_COMMIT=e3f7d9ff1f5d7f8280de3ece9000b7117f66bcf4",
     "ISAAC_LAB_COMMIT=0000000000000000000000000000000000000001", {"isaaclab"}),
    ("versions.env", "ISAAC_SIM_ARCHIVE_GB=13", "ISAAC_SIM_ARCHIVE_GB=14", {"isaacsim"}),
    ("versions.env", "ISAAC_SIM_VERSION=6.2.0.0", "ISAAC_SIM_VERSION=6.2.1.0", {"isaacsim", "isaaclab"}),
    ("versions.env", "UV_VERSION=0.12.9", "UV_VERSION=0.12.10", {"base", "isaaclab"}),
    ("versions.env", "NVIDIA_CTK_VERSION=1.20.3-1", "NVIDIA_CTK_VERSION=1.20.4-1", {"containers"}),
    ("versions.env", "DOCKER_VERSION=5:29.10.2-1~ubuntu.24.04~noble", "DOCKER_VERSION=5:29.10.3-1~ubuntu.24.04~noble",
     {"addon:docker"}),
    ("prelude-log.sh", "printf 'PAI-PROGRESS %s", "printf 'PAI-PROGRESS: %s", set()),
    ("lib/status.py", "def last_run():", "def last_run():\n    pass", set()),
])
def test_what_changes_which_revision(tmp_path, name, old, new, changed):
    root = copy_sources(tmp_path)
    before = revisions(render.render(EXAMPLE, root))
    edit(root, name, old, new)
    after = revisions(render.render(EXAMPLE, root))
    assert {k for k in before if before[k] != after[k]} == changed


def test_core_prelude_changes_every_revision_but_logging_changes_only_the_document(tmp_path):
    root = copy_sources(tmp_path)
    first = render.render(EXAMPLE, root)
    edit(root, "prelude-core.sh", "say() { printf '%s\\n' \"$*\"; }", "say() { printf '%s\\n' \"$*\" || true; }")
    second = render.render(EXAMPLE, root)
    assert all(revisions(first)[k] != revisions(second)[k] for k in revisions(first))
    edit(root, "prelude-log.sh", "local i\n", "local i=0\n")
    third = render.render(EXAMPLE, root)
    assert revisions(third) == revisions(second)
    assert third.manifest["setup_revision"] != second.manifest["setup_revision"]
    assert third.manifest["documents"]["runtime"]["library_sha256"] != second.manifest["documents"]["runtime"]["library_sha256"]


def test_the_release_is_embedded_in_every_document(rendered):
    release = render.load_versions(DESKTOP / "versions.env")["PAI_DESKTOP_RELEASE"]
    assert rendered.manifest["release"] == int(release)
    for key, content in rendered.content.items():
        doc = json.loads(content)
        assert f"(release {release})" in doc["description"]
        if key != "runtime":
            assert rendered.manifest["documents"][key]["doc_rev"] in doc["description"]
            assert f"readonly PAI_RELEASE='{release}'" in rendered.blocks[key]
    assert "Never installs a GPU driver" in json.loads(rendered.content["setup"])["description"]


def test_strip_drops_comments_and_keeps_shebangs_and_modulefile_cookies():
    text = "#!/bin/sh\n# a comment\n  # indented\n#\n#%Module1.0\n#PAI-QUIET marker\necho a # trailing\n\n\n\nb\n"
    assert render.strip(text) == "#!/bin/sh\n#%Module1.0\n#PAI-QUIET marker\necho a # trailing\n\nb\n"


# ------------------------------------------------------------------------------------------------ parameters

def test_parameters_are_env_var_strings_with_anchored_re2_compatible_rules(rendered):
    expected = {"setup": {"RunId", "Stages", "Mode", "Smoke", "AcceptEula"}, "addon-ros2": {"RunId", "Mode"},
                "addon-docker": {"RunId", "Mode"}, "addon-isaaclab-image": {"RunId", "Mode"}, "status": set(),
                "cancel": {"RunId"}, "logs": {"Step", "RunId", "Lines"}, "image-prepare": {"RunId"},
                "image-generalize": {"RunId"}, "runtime": set()}
    for key, content in rendered.content.items():
        params = json.loads(content).get("parameters", {})
        assert set(params) == expected[key], key
        for name, p in params.items():
            assert p["type"] == "String" and p["interpolationType"] == "ENV_VAR" and p["description"]
            assert ("allowedPattern" in p) != ("allowedValues" in p)
            if "allowedPattern" in p:
                pattern = p["allowedPattern"]
                assert pattern.startswith("^") and pattern.endswith("$") and not render.RE2_UNSAFE.search(pattern)
                assert re.fullmatch(pattern, p["default"])
            else:
                assert p["default"] in p["allowedValues"]
    assert not any("AllowReboot" in rendered.content[k] for k in USER_DOCS)
    assert not any(re.search(r"(?i)token|password|secret|owner|user|url|commit|image", n)
                   for c in rendered.content.values() for n in json.loads(c).get("parameters", {}))


@pytest.mark.parametrize("doc,name,good,bad", [
    ("setup", "RunId", ["pai-20261218091522-4c1d9e", "manual", "abc"],
     ["ab", "../etc", "Pai-1", "a;b", "a b", "a" * 64, "-abc", "a/b", "$(id)"]),
    ("setup", "Stages", ["all", "base", "base,isaacsim,isaaclab,containers,pai"],
     ["", "base;id", "base,", "Base", "a,b,c,d,e,f,g", ",".join(["base"] * 7)]),
    ("setup", "Mode", ["install", "repair", "bake"], ["remove", "INSTALL", ""]),
    ("addon-docker", "Mode", ["install", "repair", "remove"], ["bake", ""]),
    ("setup", "Smoke", ["no", "yes"], ["true", "1"]),
    ("cancel", "RunId", ["current", "pai-20261218091522-4c1d9e"], ["Current", "../x", "a" * 64, "a b"]),
    ("logs", "Lines", ["1", "200", "999"], ["0", "1000", "-1", "1e3", "01"]),
    ("logs", "RunId", ["last", "manual-0123456789ab"], ["../last", "Last"]),
    ("logs", "Step", ["s99-finish", "s20-base", "s20-ros2", "s10-kernel"], ["status", "../s20", "s20-base;id"]),
])
def test_parameter_rules_accept_and_refuse(rendered, doc, name, good, bad):
    p = json.loads(rendered.content[doc])["parameters"][name]

    def ok(value):
        if "allowedValues" in p:
            return value in p["allowedValues"]
        return re.fullmatch(p["allowedPattern"], value) is not None

    assert all(ok(v) for v in good) and not any(ok(v) for v in bad)


def test_the_scripts_check_the_same_rules_as_the_documents(rendered):
    for key in rendered.blocks:
        block = rendered.blocks[key]
        for name, p in json.loads(rendered.content[key]).get("parameters", {}).items():
            rule = p.get("allowedPattern") or "|" + "|".join(p["allowedValues"]) + "|"
            assert f"readonly PAI_P_{name}='{rule}'" in block, (key, name)


def test_every_script_reads_exactly_its_declared_parameters():
    # Parameters reach the scripts only as SSM_<Name>, and only through pai_param, which checks them again. The
    # prelude reads RunId and Mode (pai_run_init) and Stages (pai_selected) where a document declares them.
    src = render.Sources()
    prelude = "\n".join(code_lines(src.files["prelude-core.sh"]))
    assert set(re.findall(r'pai_param ("?\$?\w+"?)', prelude)) == {"RunId", "Mode", "Stages", '"$n"'}
    assert re.findall(r"SSM_\w*", prelude) == ["SSM_", "SSM_"]
    for key, doc in src.catalog["documents"].items():
        declared = set(doc["parameters"])
        bodies = "\n".join(line for s in doc["steps"] for line in code_lines(src.files[s["file"]]))
        assert "SSM_" not in bodies, key
        read = set(re.findall(r"pai_param (\w+)", bodies))
        guarded = set(re.findall(r"PAI_PARAMS == \*(\w+)\*", bodies))
        if "pai_run_init" in bodies or "pai_enter" in bodies:
            read |= {"RunId"} | ({"Mode", "Stages"} & declared)
        assert read - guarded <= declared, (key, read - guarded - declared)
        assert declared <= read, (key, declared - read)


# ------------------------------------------------------------------------------------------------ site and pins

@pytest.mark.parametrize("changes,message", [
    ({"cluster_id": None}, "cluster_id is required"),
    ({"pai_cli__commit": None}, "pai_cli.commit is required"),
    ({"cluster_id": "edh-bad id"}, "cluster_id"),
    ({"pai_cli__commit": "abc"}, "pai_cli.commit"),
    ({"pai_cli__repository": "http://github.com/a/b.git"}, "pai_cli.repository"),
    ({"pai_cli__repository": "https://user:secret@github.com/a/b.git"}, "pai_cli.repository"),
    ({"pai_cli__repository": "https://github.com/a/b.git'; id; '"}, "pai_cli.repository"),
    ({"settings_parameter": "relative/path"}, "settings_parameter"),
    ({"edh__endpoint": "http://edh.example.com"}, "edh.endpoint"),
    ({"edh__tls_pin_sha256": "ABC"}, "edh.tls_pin_sha256"),
    ({"edh__tls_pin_sha256": "a" * 64, "edh__ca_bundle_b64": base64.b64encode(b"-----BEGIN CERTIFICATE-----\n").decode()},
     "not both"),
    ({"edh__ca_bundle_b64": base64.b64encode(b"not a certificate").decode()}, "certificates only"),
    ({"edh__ca_bundle_b64": base64.b64encode(b"-----BEGIN CERTIFICATE-----\n-----BEGIN PRIVATE KEY-----").decode()},
     "certificates only"),
    ({"isaac_lab_image__repository": "physical-ai/isaaclab"}, "both repository and tag"),
    ({"isaac_lab_image__repository": "Physical/Upper", "isaac_lab_image__tag": "v1"}, "isaac_lab_image.repository"),
    ({"isaacsim_archive_mirror_s3_uri": "https://example.com/archive.zip"}, "isaacsim_archive_mirror_s3_uri"),
    ({"pai_cli__artifact_s3_uri": "s3://example-pai-artifacts/pai-cli/source.tar.gz"}, "both artifact_s3_uri and"),
    ({"pai_cli__artifact_sha256": "a" * 64}, "both artifact_s3_uri and"),
    ({"pai_cli__artifact_s3_uri": "https://example.com/source.tar.gz", "pai_cli__artifact_sha256": "a" * 64},
     "pai_cli.artifact_s3_uri"),
    ({"pai_cli__artifact_s3_uri": "s3://example-pai-artifacts/pai-cli/source.tar.gz", "pai_cli__artifact_sha256": "A" * 64},
     "pai_cli.artifact_sha256"),
    ({"subordinate_ids__base": 60000}, "subordinate_ids.base"),
    ({"subordinate_ids__directory_max_id": 2000000}, "above directory_max_id"),
    ({"subordinate_ids__base": 2 ** 31}, "2^32"),
    ({"subordinate_ids__uid_offset": True}, "uid_offset"),
    ({"unexpected": 1}, "unknown keys"),
    ({"edh__token": "x"}, "unknown keys in edh"),
    ({"schema": "other"}, "schema"),
])
def test_site_files_are_validated(changes, message):
    with pytest.raises(render.RenderError, match=re.escape(message)):
        render.load_site(site(**changes))


def test_values_with_quotes_never_reach_a_script():
    for bad in ("a'b", "a\\b", "a\nb", "\u00e9"):
        with pytest.raises(render.RenderError):
            render.quote(bad, "x")
    assert render.quote("ok-1", "x") == "'ok-1'"


def test_versions_env_values_match_their_classes(tmp_path):
    versions = render.load_versions(DESKTOP / "versions.env")
    assert re.fullmatch(r"[0-9a-f]{64}", versions["ISAAC_SIM_ARCHIVE_SHA256"])
    assert re.fullmatch(r"[0-9a-f]{40}", versions["ISAAC_LAB_COMMIT"])
    assert versions["DRIVER_MIN_MAJOR"] == "580" and versions["DRIVER_TESTED_BRANCH"] == "595"
    assert versions["NVIDIA_CTK_VERSION"] != "1.20.2-1" and versions["ISAAC_LAB_VERSION"].startswith("v3.0.")
    assert "isaacsim" not in versions["ISAAC_LAB_EXTRAS"].split()
    for line, message in [("UV_SHA256=abc", "class _SHA256"), ("UV_URL=http://example.com/x", "class _URL"),
                          ("ODD_THING=1", "no known value class"), ("UV_VERSION='1'", "quotes"),
                          ("UV_VERSION=$(id)", "quotes"), ("not a line", "KEY=VALUE")]:
        path = tmp_path / "versions.env"
        path.write_text(f"PAI_DESKTOP_RELEASE=1\n{line}\n")
        with pytest.raises(render.RenderError, match=re.escape(message)):
            render.load_versions(path)
    path.write_text("UV_VERSION=1\n")
    with pytest.raises(render.RenderError, match="PAI_DESKTOP_RELEASE"):
        render.load_versions(path)


def test_the_catalog_is_consistent():
    src = render.Sources()
    versions = src.versions
    for key, doc in src.catalog["documents"].items():
        for step in doc["steps"]:
            assert (DESKTOP / step["file"]).is_file()
            assert set(step.get("uses", [])) <= set(versions)
            assert set(step.get("site", [])) <= set(render.SITE_KEYS)
    stages = [s["stage"] for s in src.catalog["documents"]["setup"]["steps"] if s["kind"] == "revision"]
    assert stages == list(SETUP_STAGES)
    used = {pin for d in src.catalog["documents"].values() for s in d["steps"] for pin in s.get("uses", [])}
    assert set(versions) - used <= {"PAI_DESKTOP_RELEASE", "ISAAC_LAB_HOSTS"}, set(versions) - used


@pytest.mark.parametrize("mutate,message", [
    (lambda c: c["documents"]["setup"]["steps"].insert(3, dict(c["documents"]["setup"]["steps"][-1], name="s21-x")),
     "finally step"),
    (lambda c: c["documents"]["setup"]["steps"][2].update(uses=["NO_SUCH_PIN"]), "NO_SUCH_PIN"),
    (lambda c: c["documents"]["setup"]["steps"][2].update(requires=["nothing"]), "unknown stage"),
    (lambda c: c["documents"]["setup"]["steps"][2].update(timeout=20), "timeout"),
    (lambda c: c["documents"]["setup"]["steps"][2].update(kind="sometimes"), "unknown kind"),
    (lambda c: c["documents"]["setup"]["steps"][2].update(onFailure="successAndExit"), "onFailure"),
    (lambda c: c["documents"].update(runtime=c["documents"]["status"]), "reserved"),
    (lambda c: c["parameters"]["run_id"].update(allowedPattern="^(?=a)[a-z]+$"), "RE2"),
    (lambda c: c["parameters"]["run_id"].update(allowedPattern="[a-z]+"), "anchored"),
    (lambda c: c["parameters"]["log_lines"].update(default="0"), "default"),
])
def test_catalog_mistakes_are_refused(tmp_path, mutate, message):
    root = copy_sources(tmp_path)
    catalog = json.loads((root / "catalog.json").read_text())
    mutate(catalog)
    (root / "catalog.json").write_text(json.dumps(catalog))
    with pytest.raises(render.RenderError, match=message):
        render.render(EXAMPLE, root)


def test_a_source_with_a_reserved_delimiter_or_non_ascii_text_is_refused(tmp_path):
    root = copy_sources(tmp_path)
    edit(root, "ops/logs.sh", "PAI_MODE=install", "PAI_MODE=install\n# PAI_PY_EOF")
    with pytest.raises(render.RenderError, match="delimiter"):
        render.render(EXAMPLE, root)
    root = copy_sources(tmp_path / "second")
    edit(root, "ops/logs.sh", "PAI_MODE=install", "PAI_MODE=install # na\u00efve")
    with pytest.raises(render.RenderError, match="non-ASCII"):
        render.render(EXAMPLE, root)


def test_the_pai_cli_lock_is_fully_pinned_and_hashed():
    lock = (DESKTOP / "pai-cli.requirements.txt").read_text()
    entries = re.findall(r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)", lock, re.M)
    names = {n.lower() for n, _ in entries}
    assert {"click", "boto3", "zarr", "numpy", "opencv-python", "pandas", "pyarrow", "setuptools"} <= names
    blocks = re.split(r"\n(?=[A-Za-z0-9_.-]+==)", lock.split("\n", 2)[2])
    assert all("--hash=sha256:" in b for b in blocks if re.match(r"[A-Za-z0-9_.-]+==", b))
    assert not re.search(r"^-e |git\+|https?://", lock, re.M)
    project = (REPO / "pyproject.toml").read_text()
    for dependency in re.findall(r'^\s+"([A-Za-z0-9_-]+)[>=<]', project.split("[project.optional-dependencies]")[0], re.M):
        assert dependency.lower() in names, dependency


# ------------------------------------------------------------------------------------------------ safety rules

def test_downloads_are_https_only_and_never_piped_into_a_shell():
    for name, text in shell_sources().items():
        for line in code_lines(text):
            if re.search(r"\bcurl\b", line) and "command -v" not in line:
                https = "--proto '=https'" in line and "--tlsv1.2" in line
                imds = "--proto '=http'" in line and ("169.254.169.254" in line or "--noproxy '*'" in line)
                assert https or imds, (name, line)
                assert not re.search(r"\s(-k|--insecure)(\s|$)", line), (name, line)
            assert not re.search(r"\|\s*(sudo\s+)?(ba|da)?sh\b|verify=False|--no-verify-ssl"
                                 r"|sslverify|PYTHONHTTPSVERIFY|GIT_SSL_NO_VERIFY|allowInsecureDownload", line, re.I), (name, line)


def test_downloads_run_as_the_installer_account():
    text = shell_sources()
    fetches = [(n, l) for n, t in text.items() for l in code_lines(t) if re.search(r"\bcurl\b.*\s-o\s", l)]
    assert all("as_installer -- curl" in l or "-o /dev/null" in l for _, l in fetches), fetches
    for name, body in text.items():
        if name.startswith(("stages/", "addons/")):
            assert not re.search(r"^\s*(git|uv|unzip|pip|/usr/local/bin/uv)\s", without_heredocs(body), re.M), name


@pytest.mark.parametrize("pattern,allowed", [
    (r"\bfull-upgrade\b|\bdist-upgrade\b|apt-get[^\n]*\bupgrade\b|\bubuntu-drivers\b|nvidia-driver-|NVIDIA-Linux-", set()),
    (r"(^\s*|[;&|]\s*)(reboot|shutdown|poweroff|halt)\b|systemctl\s+(reboot|poweroff|kexec)|\binit\s+[06]\b", set()),
    (r"\bexit 194\b", set()),
    (r"usermod\s+-a?G|gpasswd|adduser\s+\S+\s+docker|chmod\s+[0-7]*777|chmod[^\n]*\bo\+w", set()),
    (r"--privileged|dockerd-rootless-setuptool|security-credentials|0\.0\.0\.0|AllowReboot|set\s+-o\s+xtrace", set()),
    (r"(podman|docker)\s+run[^\n]*\s-p\s", set()),
    (r"PAI_APT_KERNEL|IMAGE_KERNEL_LINE|--kernel\b|update-grub|update-initramfs|apt-mark (un)?hold|/etc/modprobe\.d/"
     r"|/etc/default/grub|(pai_apt_install|apt-get)[^\n]*\b(linux-(image|headers|modules)|dkms)", set()),
    (r"/etc/X11/xorg\.conf", {"image/generalize.sh", "lib/setup.py"}),
    (r"apparmor_restrict_unprivileged_userns", {"stages/50-containers.sh"}),
])
def test_forbidden_constructs(pattern, allowed):
    hits = {name for name, text in sources().items()
            if any(re.search(pattern, line) for line in code_lines(text))}
    assert hits <= allowed, hits - allowed


def test_every_step_but_finish_stops_on_a_cancelled_run_and_finish_always_cleans_up():
    prelude = (DESKTOP / "prelude-core.sh").read_text()
    enter = prelude[prelude.index("pai_enter() {"):prelude.index("pai_on_err() {")]
    assert enter.index("== finally ]] && return 0") < enter.index("pai_py cancelled") < enter.index("lease-enter")
    finish = (DESKTOP / "steps" / "99-finish.sh").read_text()
    for cleanup in ("lease-release", "snap refresh --unhold", "rm -f /usr/sbin/policy-rc.d", "! pai_py busy", "prune",
                    "summary", "status 1", "exit 0"):
        assert cleanup in finish, cleanup
    # The service-start guard's token belongs to the step that set it: finish (which runs after every run, also a
    # refused or waiting one) never removes it, and pai_quiet off removes only the caller's own token.
    assert "pai_quiet off" not in code_lines_text(finish)
    quiet = prelude[prelude.index("pai_quiet() {"):prelude.index("pai_origin_pin() {")]
    assert '$(<"$t") == "$$"' in quiet and 'rm -f "$PAI_RUNDIR/apt-quiet"' not in quiet
    assert "result == failed ]] && pai_py cancelled" in prelude


def test_image_prepare_runs_only_on_a_bake_desktop_and_never_changes_the_kernel():
    text = (DESKTOP / "image" / "prepare.sh").read_text()
    catalog = json.loads((DESKTOP / "catalog.json").read_text())
    prepare = catalog["documents"]["image-prepare"]
    # The EDH-native bake only (the image carries EDH's own driver): s00-prepare refuses every other machine
    # before any write.
    assert prepare["target"] == "bake-desktop"
    kernel_step = next(s for s in prepare["steps"] if s["name"] == "s10-kernel")
    assert "IMAGE_KERNEL_LINE" not in kernel_step["uses"]
    assert "IMAGE_KERNEL_LINE" not in (DESKTOP / "versions.env").read_text()
    code = code_lines_text(text)
    for forbidden in ("pai_apt", "apt-get", "apt-mark", "update-grub", "update-initramfs", "exit 194", "reboot",
                      "modprobe.d", "grub", "linux-image", "linux-modules", "linux-headers", "dkms", "PAI_ON == builder",
                      "mokutil", "edh_bootstrap_*"):
        assert forbidden not in code, forbidden  # the bake desktop's kernel and driver are EDH's
    assert code.index("pai_enter") < code.index('[[ $PAI_ON == desktop ]] || die 65') < code.index("pai_edh_state")
    for check in ("pai_edh_state", "die 75", "modinfo -k", "PIN_DRIVER_MIN_MAJOR", "pai_newest_kernel",
                  "PAI-IMAGE-BUILDER", "image-prepared.json", "systemctl enable pai-xconfig-busid.service"):
        assert check in text, check


def code_lines_text(text):
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def test_the_image_documents_embed_the_x_boot_unit_verbatim(rendered):
    script = rendered.scripts[("image-prepare", "s10-kernel")]
    for name, variable in (("pai-xconfig-busid", "PAI_EMBED_PAI_XCONFIG_BUSID"),
                           ("pai-xconfig-busid.service", "PAI_EMBED_PAI_XCONFIG_BUSID_SERVICE")):
        body = (DESKTOP / "image" / name).read_text()
        assert f"IFS= read -r -d '' {variable} <<'PAI_EMBED_EOF' || true\n{body}PAI_EMBED_EOF\n" in script, name
    # The embedded files are part of the step revision: a changed boot unit changes the document.
    changed = render.Sources(DESKTOP)
    changed.files["image/pai-xconfig-busid"] += "# changed\n"
    step = next(s for s in changed.catalog["documents"]["image-prepare"]["steps"] if s["name"] == "s10-kernel")
    assert changed.embedded(step) != render.Sources(DESKTOP).embedded(step)


def test_generalize_on_a_bake_desktop_needs_image_prepare_and_removes_the_builder_identity():
    text = (DESKTOP / "image" / "generalize.sh").read_text()
    check = text.index('die 69 "image-prepare did not prepare this desktop')
    first_removal = text.index("gone ")
    assert check < first_removal and text.index("pai_py busy") < check
    identity = text[text.index("# What identifies this builder"):text.index(": >/etc/machine-id")]
    for path in ("/etc/dcv/dcv.pem", "/etc/krb5.keytab", "/etc/sssd/sssd.conf", "/var/lib/sss/db/*",
                 '"/root/edh_bootstrap_$PAI_IID"', "/etc/ssh/ssh_host_*_key", "/var/lib/systemd/random-seed",
                 "cloud-init clean --logs"):
        assert path in identity, path
    assert "if [[ $PAI_ON == desktop ]]; then" in identity.splitlines()[0] or "PAI_ON == desktop" in text
    assert text.rstrip().splitlines()[-1] == "printf 'PAI-IMAGE-MANIFEST %s\\n' \"$manifest\""
    # The installed software stays. An image needs root-owned Isaac trees: generalize refuses trees someone else owns
    # (it never fixes their ownership, because they may hold that person's changes), before it removes anything.
    code = code_lines_text(text)
    assert "/var/lib/amazon/ssm" not in text
    refusal = text.index("for opt in /opt/isaacsim /opt/isaaclab; do")
    assert check < refusal < first_removal
    assert 'other=$(find "$opt" -xdev ! -user root ! -type l -print -quit)' in code and "die 69" in code[code.index("for opt in"):]
    assert "pai_tree_root" not in code and "chown" not in code
    assert not [line for line in code.splitlines() if "/opt/isaac" in line and ("gone" in line or "rm " in line)]


def test_isaac_sim_converges_and_a_new_tree_never_leaves_isaac_lab_unnoticed():
    sim = code_lines_text((DESKTOP / "stages" / "30-isaacsim.sh").read_text())
    keep = sim.index('if [[ $PAI_MODE != repair ]] && pai_quick; then')
    replace = sim.index("\nelse\n", keep)
    done = sim.index("\nfi\n", replace)
    # Outside repair mode a tree with the pinned archive's record is kept: no download, no move, no extraction.
    for work in ("pai_download", "aws s3 cp", 'mv -T "$tree"', "unzip", "pai_tree_root", 'pai_put "$record"'):
        assert replace < sim.index(work) < done, work
    # A new tree drops Isaac Lab's links into its pip_prebundle folders: the isaaclab stage must run again.
    assert replace < sim.index("pai_py marker-del stages isaaclab") < done
    # The 13 GB archive never stays behind once a tree is in place (also older versions' archives).
    cleanup = sim.index("-name 'isaac-sim-*.zip' -delete")
    assert done < cleanup < sim.index("pai_stage_done") and "if " not in sim[done:cleanup]
    assert '"layout": %s' in sim and 'grep -qs "\\"layout\\": $layout," "$record"' in sim
    lab = (DESKTOP / "stages" / "40-isaaclab.sh").read_text()
    quick = lab[lab.index("pai_quick() {"):lab.index("\npai_stage\n")]
    assert '"isaacsim_install\\": \\"$(sim_install)\\"' in quick
    assert '"isaacsim_install": "%s"' in lab and 'sha256sum <"$sim/.pai-install.json"' in lab
    generalize = (DESKTOP / "image" / "generalize.sh").read_text()
    assert '"$PAI_INSTALLER_HOME"/downloads/*' in generalize   # images carry no downloads


def test_a_private_fork_installs_a_pinned_source_archive_instead_of_a_git_fetch():
    fork = render.render(site(pai_cli__artifact_s3_uri="s3://example-pai-artifacts/pai-cli/source.tar.gz",
                              pai_cli__artifact_sha256="a" * 64))
    assert fork.manifest["site"]["pai_cli_artifact_s3_uri"] == "s3://example-pai-artifacts/pai-cli/source.tar.gz"
    assert fork.manifest["site"]["pai_cli_artifact_sha256"] == "a" * 64
    reach = re.search(r"PAI_REACH='([^']*)'", fork.blocks["setup"]).group(1)
    hosts = dict(entry.split("=", 1) for entry in reach.split(";"))["pai"].split(",")
    assert "s3.AWSREGION.AWSDOMAIN" in hosts and "github.com" not in hosts and "pypi.org" in hosts
    example_reach = re.search(r"PAI_REACH='([^']*)'", render.render(EXAMPLE).blocks["setup"]).group(1)
    assert "github.com" in dict(e.split("=", 1) for e in example_reach.split(";"))["pai"]
    stage = code_lines_text((DESKTOP / "stages" / "60-pai.sh").read_text())
    fetch, extract = stage.index("aws s3 cp"), stage.index("tar -xzf")
    # The archive is used only with its pinned digest and the commit that git archive records in it, by the
    # installer account; the shared lock and the editable install follow as for a git checkout.
    assert fetch < stage.index('pai_sha_ok "$archive" "$SITE_PAI_CLI_ARTIFACT_SHA256"') < extract
    assert fetch < stage.index("pax_headers.get(\"comment\"") < stage.index('[[ $made_from == "$SITE_PAI_CLI_COMMIT" ]]') < extract
    assert "as_installer -- tar -xzf" in stage and "--no-same-owner" in stage
    assert extract < stage.index("--require-hashes --no-deps -r \"$lock\"")


def test_root_code_uses_no_shared_temporary_folders():
    for name, text in sources().items():
        root_code = without_heredocs(text)
        assert not re.search(r"(?<![\w-])(/tmp/|/var/tmp/|/dev/shm/)", root_code), name


def test_no_writes_to_homes_apps_data_or_edh_owned_files():
    write = r"(>|\btee\s|pai_put\s|\binstall\s+-|\bcp\s|\bmv\s|\brm\s|\bmkdir\s|\bsed -i\b|\bln\s)"
    protected = (r"(?<![\w$}])/apps\b|(?<![\w$}])/data\b|\$HOME|~/|/etc/environment\b|/etc/dcv|/etc/sssd|/etc/krb5|/etc/pam\.d|/etc/security"
                 r"|/etc/sudoers|/etc/nsswitch|20auto-upgrades|/root/edh_bootstrap|/opt/edh|/etc/systemd/system/edh-"
                 r"|/etc/containers/storage\.conf|/etc/ld\.so\.preload")
    for name, text in shell_sources().items():
        for line in code_lines(without_heredocs(text)):
            line = re.sub(r"[0-9]*>>?\s*(/dev/null|&[0-9])|-o /dev/null", "", line)
            line = re.split(r"(^|[;&|]\s*|\s)(die|say|warn|echo|printf)\s", line)[0]
            if re.search(protected, line) and re.search(write, line):
                assert False, (name, line)
    assert not re.search(r"crontab\s+(-e|-r|[^-\s])", "\n".join(sources().values()))


def test_the_only_home_write_is_the_owners_gnome_settings():
    """The owner step writes the owner's dconf database, as the owner, with gsettings only; nothing else touches homes."""
    for name, text in shell_sources().items():
        if name != "steps/25-owner.sh":
            assert "owner_home" not in text, name
    step = (DESKTOP / "steps" / "25-owner.sh").read_text()
    uses = [line.strip() for line in code_lines(without_heredocs(step)) if "$owner_home" in line]
    assert uses and all('XDG_CONFIG_HOME="$owner_home/.config"' in line or line.startswith("if [[ $owner_home == /* &&")
                        for line in uses), uses
    body = step.split("<<'EOF'; then\n", 1)[1].split("\nEOF\n", 1)[0]
    commands = [line for line in body.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    assert len(commands) == 7 and all(line.startswith("gsettings set org.gnome.") for line in commands), commands


def test_the_owner_comes_from_edh_tags_and_secrets_never_reach_a_parameter_or_log(rendered):
    prelude = (DESKTOP / "prelude-core.sh").read_text()
    assert 'PAI_OWNER=$(pai_tag edh:JobOwner)' in prelude and "edh:pool_id" in prelude
    image = (DESKTOP / "addons" / "isaaclab-image.sh").read_text()
    assert "get-login-password" in image and "--password-stdin" in image and "pai_cleanup" in image
    assert re.search(r"aws ecr get-login-password[^\n]*\\\n\s*\| as_owner", image)
    for content in rendered.content.values():
        assert not re.search(r"AKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY|edh_[A-Za-z0-9]{40}|aws_secret_access_key", content)
        assert not re.search(r"(?<![\w.])\d{12}(?![\w.])", content)
    assert "PRIVACY_CONSENT=" not in "\n".join(sources().values())
    assert "OMNI_KIT_ACCEPT_EULA=YES" in (DESKTOP / "steps" / "90-verify.sh").read_text()
    assert all("OMNI_KIT_ACCEPT_EULA=YES" not in t for n, t in sources().items() if n != "steps/90-verify.sh")


def test_apt_installs_go_through_the_guard_and_third_party_repositories_are_pinned():
    for name, text in shell_sources().items():
        for line in code_lines(text):
            if re.search(r'PAI_APT\[@\]\}"? install', line):
                assert name == "prelude-core.sh", (name, line)
    for name, key in {"stages/50-containers.sh": "NVIDIA_CTK", "addons/docker.sh": "DOCKER"}.items():
        text = (DESKTOP / name).read_text()
        assert f'pai_keyring "$PIN_{key}_KEY_URL" "$PIN_{key}_KEY_FINGERPRINT"' in text and "signed-by=$keyring" in text
        assert "pai_origin_pin" in text
    ros = (DESKTOP / "addons" / "ros2.sh").read_text()
    assert '== "$PIN_ROS2_KEY_FINGERPRINT"' in ros and "PIN_ROS2_APT_SOURCE_SHA256" in ros


# ------------------------------------------------------------------------------------------------ shell syntax

def all_scripts(rendered):
    return {f"{doc}/{step}": script for (doc, step), script in rendered.scripts.items()} | {"runtime": rendered.library}


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_every_rendered_script_parses(rendered, tmp_path):
    for name, script in all_scripts(rendered).items():
        path = tmp_path / (name.replace("/", "--") + ".sh")
        path.write_text(script)
        result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, (name, result.stderr)


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not available")
def test_shellcheck_has_no_warnings(rendered, tmp_path):
    src = render.Sources()
    paths = []
    for key, doc in src.catalog["documents"].items():
        for step in doc["steps"]:
            script = rendered.scripts[(key, step["name"])]
            header = [line for line in script.split("\n") if line.startswith(("readonly PAI_STEP=", "readonly PIN_",
                                                                               "readonly SITE_"))]
            view = ("#!/bin/bash\n" + "\n".join(header) + "\n" + rendered.blocks[key] + src.files["prelude-core.sh"]
                    + src.files["prelude-log.sh"] + "PAI_PY_SRC=''\nPAI_RUNTIME=''\nPAI_BLOCK=''\n" + src.files[step["file"]])
            path = tmp_path / f"{key}--{step['name']}.sh"
            path.write_text(view)
            paths.append(str(path))
    result = subprocess.run(["shellcheck", "-s", "bash", "-S", "warning", "-e", "SC2034", *paths],
                            capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout[:4000]


def profile_snippet():
    text = (DESKTOP / "stages" / "20-base.sh").read_text()
    return re.search(r"z50-pai-desktop\.sh 0644 <<'EOF'\n(.*?)\nEOF\n", text, re.S).group(1) + "\n"


def module_snippet(paths="/opt/pai/modulefiles"):
    text = (DESKTOP / "stages" / "60-pai.sh").read_text()
    body = re.search(r"z90-pai-modules\.sh 0644 <<EOF\n(.*?)\nEOF\n", text, re.S).group(1) + "\n"
    return body.replace("\\$", "$").replace("$paths", paths)


@pytest.mark.parametrize("make", [profile_snippet, module_snippet])
def test_profile_snippets_are_safe_for_every_login_shell(tmp_path, make):
    snippet = tmp_path / "snippet.sh"
    snippet.write_text(make())
    text = snippet.read_text()
    assert not re.search(r"\bexit\b|set -[eu]|/apps|/data", text)
    for shell in ("dash", "bash", "sh"):
        if shutil.which(shell):
            assert subprocess.run([shell, "-n", str(snippet)]).returncode == 0
    if shutil.which("dash"):
        result = subprocess.run(["dash", "-uc", f'. "{snippet}"; . "{snippet}"; echo "MP=${{MODULEPATH:-}}"; echo ok'],
                                capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)})
        assert result.returncode == 0 and result.stdout.endswith("ok\n"), result.stderr
        if make is module_snippet:
            assert result.stdout.count("/opt/pai/modulefiles") == 1


def test_the_service_start_guard_is_inert_without_a_live_token(tmp_path):
    text = (DESKTOP / "prelude-core.sh").read_text()
    guard = re.search(r"<<'EOF'\n(#!/bin/sh\n.*?)\nEOF\n", text, re.S).group(1) + "\n"
    assert "docker*|containerd*|podman*" in guard and "/run/pai-desktop/apt-quiet" in guard
    script = tmp_path / "policy-rc.d"
    script.write_text(guard)
    shell = shutil.which("dash") or "sh"
    assert subprocess.run([shell, str(script), "docker.service", "start"]).returncode == 0


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_the_service_start_guard_token_is_removed_only_by_the_step_that_set_it(rendered, tmp_path):
    root = tmp_path / "root"
    (root / "run" / "pai-desktop").mkdir(parents=True)
    token = root / "run" / "pai-desktop" / "apt-quiet"
    script = tmp_path / "quiet.sh"
    env = {"PATH": os.environ["PATH"], "PAI_DESKTOP_TEST": "1", "PAI_DESKTOP_ROOT": str(root)}

    def run(body):
        script.write_text(rendered.library + body)
        return subprocess.run([shutil.which("bash"), str(script)], capture_output=True, text=True, timeout=60, env=env)

    # Another job's step (a live process) holds the token: a refused, waiting or retired job's exit keeps it.
    token.write_text(f"{os.getpid()}\n")
    assert run("pai_quiet off\n").returncode == 0 and token.read_text() == f"{os.getpid()}\n"
    # The step that set the token removes it when it ends.
    result = run('printf \'%s\\n\' "$$" >"$PAI_RUNDIR/apt-quiet"\npai_quiet off\n')
    assert result.returncode == 0 and not token.exists(), result.stderr


# ------------------------------------------------------------------------------------------------ the helper

HELPER = render.Sources().helper(list(render.HELPER_PARTS))
LINUX = sys.platform.startswith("linux")


class Desk:
    """A scratch desktop for the helper: state folders under tmp_path, commands stubbed through PATH."""

    def __init__(self, tmp_path):
        self.root = tmp_path / "root"
        self.bin = tmp_path / "bin"
        for sub in ("var/lib/pai-desktop/runs", "var/lib/pai-desktop/queue", "var/lib/pai-desktop/stages",
                    "var/lib/pai-desktop/addons", "run/pai-desktop", "var/log/pai-desktop/runs", "etc", "proc"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        self.bin.mkdir()
        self.state = self.root / "var/lib/pai-desktop"

    def stub(self, name, output="", rc=0):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\ncat <<'X'\n{output}\nX\nexit {rc}\n" if output else f"#!/bin/sh\nexit {rc}\n")
        path.chmod(0o755)

    def env(self, **extra):
        env = {"PATH": f"{self.bin}:/usr/bin:/bin", "PAI_ROOT": str(self.root), "PAI_STATE": str(self.state),
               "PAI_RUNDIR": str(self.root / "run/pai-desktop"), "PAI_LOGS": str(self.root / "var/log/pai-desktop"),
               "PAI_PUBLIC": str(self.root / "var/lib/pai-desktop-public")}
        env.update(extra)
        return env

    def run(self, *args, stdin=None, timeout=60, **extra):
        return subprocess.run([sys.executable, "-I", "-c", HELPER, *map(str, args)], input=stdin, text=True,
                              capture_output=True, env=self.env(**extra), timeout=timeout)

    def lease(self, **fields):
        data = {"run": "run-a", "doc": "setup", "kind": "setup", "step": "s30-isaacsim", "state": "running",
                "boot_id": "unknown", "pid": os.getpid(), "pid_start": "", "started": time.time(),
                "heartbeat": time.time(), "grace_until": 0}
        data.update(fields)
        (self.state / "lease.json").write_text(json.dumps(data))
        return data


@pytest.fixture
def desk(tmp_path):
    return Desk(tmp_path)


def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_markers_and_add_on_info(desk):
    assert desk.run("marker-get", "stages", "base").stdout == "\n"
    assert desk.run("marker-put", "stages", "base", "abc", "run-a").returncode == 0
    assert desk.run("marker-get", "stages", "base").stdout.strip() == "abc"
    desk.run("marker-put", "addons", "isaaclab-image", "def", "run-a", "digest=sha256:" + "0" * 64)
    assert desk.run("marker-field", "addons", "isaaclab-image", "digest").stdout.strip() == "sha256:" + "0" * 64
    desk.run("marker-del", "stages", "base")
    assert desk.run("marker-get", "stages", "base").stdout.strip() == ""


def test_run_records_belong_to_one_document_and_restart_when_sent_again(desk):
    assert desk.run("run-new", "run-a", "setup", "setup", "r1", "1", "i-0123456789abcdef0", "jdoe", "desktop").returncode == 0
    assert desk.run("run-verified", "run-a").returncode == 0 and desk.run("run-verified", "run-b").returncode == 1
    desk.run("run-step", "run-a", "s30-isaacsim", "isaacsim", "failed", "1", "download failed")
    assert desk.run("run-get", "run-a", "failed_step").stdout.strip() == "s30-isaacsim"
    assert desk.run("run-stage", "run-a", "isaacsim").stdout.strip() == "failed"
    assert desk.run("run-new", "run-a", "addon", "addon-ros2", "r2", "1", "i-0123456789abcdef0", "jdoe", "desktop").returncode == 1
    desk.run("run-new", "run-a", "setup", "setup", "r1", "1", "i-0123456789abcdef0", "jdoe", "desktop")
    assert desk.run("run-get", "run-a", "failed_step").stdout.strip() == ""
    assert desk.run("run-stage", "run-a", "isaacsim").stdout.strip() == ""


CMD_A = "1a2b3c4d-0000-4000-8000-00000000000a"
CMD_B = "1a2b3c4d-0000-4000-8000-00000000000b"
CMD_C = "1a2b3c4d-0000-4000-8000-00000000000c"


def test_a_run_belongs_to_one_ssm_command_while_it_lives(desk):
    def new(cmd):
        return desk.run("run-new", "run-a", "setup", "setup", "r1", "1", "i-0123456789abcdef0", "jdoe", "desktop", cmd)

    assert new(CMD_A).returncode == 0
    desk.run("run-step", "run-a", "s20-base", "base", "ok", "0")
    # A repeated SendCommand (the same run id and document, another command) changes nothing and stops.
    second = new(CMD_B)
    assert second.returncode == 73 and CMD_A in second.stdout
    assert desk.run("run-stage", "run-a", "base").stdout.strip() == "ok"
    assert desk.run("run-verified", "run-a", CMD_A).returncode == 0
    assert desk.run("run-verified", "run-a", CMD_B).returncode == 1
    # The lease is command A's alone.
    assert desk.run("lease-acquire", "run-a", "setup", "setup", "r1", "s00-prepare", os.getpid(), 0, CMD_A).returncode == 0
    started = time.time()
    refused = desk.run("lease-acquire", "run-a", "setup", "setup", "r1", "s00-prepare", os.getpid(), 600, CMD_B)
    assert refused.returncode == 73 and "already holds the PAI job lease" in refused.stdout and time.time() - started < 10
    assert desk.run("lease-enter", "run-a", "setup", "s10-preflight", os.getpid(), CMD_B).returncode == 69
    assert desk.run("lease-enter", "run-a", "setup", "s10-preflight", os.getpid(), CMD_A).returncode == 0
    assert desk.run("lease-release", "run-a", "setup", CMD_B).returncode == 1
    lease = json.loads((desk.state / "lease.json").read_text())
    assert lease["command"] == CMD_A
    # Killed without its finish (state running, lease stale, created long ago): a new command may take the run id.
    record = json.loads((desk.state / "runs" / "run-a.json").read_text())
    record.update(state="running", created_t=time.time() - 1000)
    (desk.state / "runs" / "run-a.json").write_text(json.dumps(record))
    desk.lease(run="run-a", doc="setup", command=CMD_A, pid=dead_pid(), grace_until=time.time() - 1)
    assert new(CMD_C).returncode == 0 and desk.run("run-verified", "run-a", CMD_C).returncode == 0
    # After the run ended, the same id starts again; a step that cannot tell its command id counts as the same.
    desk.run("summary", "run-a", "base")
    assert new(CMD_B).returncode == 0 and desk.run("run-verified", "run-a", CMD_A).returncode == 1
    assert desk.run("run-verified", "run-a", "").returncode == 0


def test_the_lease_is_taken_entered_left_and_released_by_its_own_run(desk):
    assert desk.run("lease-acquire", "run-a", "setup", "setup", "r1", "s00-prepare", os.getpid(), 0).returncode == 0
    lease = json.loads((desk.state / "lease.json").read_text())
    assert lease["run"] == "run-a" and lease["doc"] == "setup" and lease["state"] == "running"
    assert desk.run("lease-enter", "run-a", "setup", "s10-preflight", os.getpid()).returncode == 0
    assert desk.run("lease-enter", "run-b", "setup", "s10-preflight", os.getpid()).returncode == 69
    assert desk.run("lease-enter", "run-a", "addon-ros2", "s10-check", os.getpid()).returncode == 69
    desk.run("lease-leave", "run-a", "setup")
    lease = json.loads((desk.state / "lease.json").read_text())
    assert lease["pid"] == 0 and lease["grace_until"] > time.time() + 100 and lease["state"] == "between-steps"
    assert desk.run("lease-release", "run-b", "setup").returncode == 1
    assert desk.run("lease-release", "run-a", "setup").returncode == 0 and not (desk.state / "lease.json").exists()


def test_a_second_job_waits_and_a_third_job_is_refused_at_once(desk):
    desk.lease()
    waited = desk.run("lease-acquire", "run-b", "addon", "addon-ros2", "r2", "s00-prepare", os.getpid(), 0)
    assert waited.returncode == 73 and "Waiting for PAI run run-a" in waited.stdout
    (desk.state / "queue" / "run-c.json").write_text(json.dumps(
        {"run": "run-c", "kind": "addon", "doc": "addon-docker", "pid": os.getpid(), "pid_start": "",
         "since": "", "heartbeat": time.time()}))
    started = time.time()
    busy = desk.run("lease-acquire", "run-d", "setup", "setup", "r1", "s00-prepare", os.getpid(), 600)
    assert busy.returncode == 73 and "Desktop busy" in busy.stdout and time.time() - started < 10
    assert not (desk.state / "queue" / "run-d.json").exists()


def test_the_same_run_id_of_another_document_does_not_share_the_lease(desk):
    desk.lease(run="run-a", doc="setup")
    assert desk.run("lease-acquire", "run-a", "addon", "addon-ros2", "r2", "s00-prepare", os.getpid(), 0).returncode == 73


@pytest.mark.parametrize("fields,taken", [
    ({"pid": 0, "grace_until": time.time() + 120}, False),       # between two steps of the holder
    ({"pid": 0, "grace_until": time.time() - 1}, True),           # the holder ended without its next step
    ({"heartbeat": time.time() - 1000}, True),                    # the heartbeat stopped 15 minutes ago
    ({"boot_id": "an-older-boot"}, True),                         # the machine rebooted under the holder
    ({"boot_id": "an-older-boot", "state": "rebooting"}, False),  # the holder asked for that reboot
])
def test_stale_leases_are_taken_over_and_live_ones_are_not(desk, fields, taken):
    desk.lease(**fields)
    result = desk.run("lease-acquire", "run-b", "setup", "setup", "r1", "s00-prepare", os.getpid(), 0)
    assert (result.returncode == 0) == taken
    if taken:
        assert "taking over the stale PAI job lease of run run-a" in result.stdout


def test_a_dead_holder_without_grace_is_stale(desk):
    desk.lease(pid=dead_pid())
    assert desk.run("lease-acquire", "run-b", "setup", "setup", "r1", "s00-prepare", os.getpid(), 0).returncode == 0


def test_a_cancelled_waiting_job_stops(desk):
    desk.lease()
    (desk.state / "runs" / "run-b.cancel").write_text("now\n")
    result = desk.run("lease-acquire", "run-b", "setup", "setup", "r1", "s00-prepare", os.getpid(), 600)
    assert result.returncode == 143 and desk.run("cancelled", "run-b").returncode == 0
    assert desk.run("cancelled", "run-c").returncode == 1


def test_the_heartbeat_ends_with_its_step(desk):
    desk.lease()
    started = time.time()
    assert desk.run("heartbeat", "run-a", "setup", dead_pid(), timeout=20).returncode == 0
    assert time.time() - started < 10


def test_busy_reports_a_live_lease_or_a_waiting_job(desk):
    assert desk.run("busy").returncode == 1
    desk.lease()
    assert desk.run("busy").returncode == 0


def test_the_release_floor_and_the_high_water_mark(desk):
    assert desk.run("floor", stdin='{"schema": "pai.edh.desktop-software/1", "min_release": 3}').stdout.strip() == "3"
    assert desk.run("floor", stdin='{"release": 3}').returncode == 2
    assert desk.run("floor", stdin='{"min_release": true}').returncode == 2
    assert desk.run("hwm-check", 2).returncode == 0
    assert desk.run("hwm-check", 1).returncode == 1 and desk.run("hwm-check", 1).stdout.strip() == "2"
    assert desk.run("hwm-check", 5, "ro").returncode == 0
    assert (desk.state / "release-hwm").read_text().strip() == "2"
    assert desk.run("hwm-check", 5).returncode == 0 and (desk.state / "release-hwm").read_text().strip() == "5"


def test_etc_environment_is_parsed_never_sourced(desk):
    (desk.root / "etc" / "environment").write_text(
        'PATH="/usr/local/sbin:/usr/bin"\n# SOCA Environment Variable, [SOCA_DO_NOT_DELETE]\n'
        "EDH_CLUSTER_ID=edh-example\n#export http_proxy=\nhttps_proxy='http://proxy.example.com:3128'\n"
        "export no_proxy=localhost,169.254.169.254\nEDH_DCV_SESSION_OWNER=j\\ doe\nEDH_CLUSTER_ID=edh-second\n"
        "BROKEN=$(touch /should-not-exist)\n")
    result = desk.run("env-get", desk.root / "etc" / "environment", "EDH_CLUSTER_ID", "http_proxy", "https_proxy",
                      "no_proxy", "EDH_DCV_SESSION_OWNER", "MISSING")
    assert result.stdout.splitlines() == ["EDH_CLUSTER_ID=edh-second", "https_proxy=http://proxy.example.com:3128",
                                          "no_proxy=localhost,169.254.169.254", "EDH_DCV_SESSION_OWNER=j doe"]


def test_redaction_hides_url_credentials_and_authorization_headers(desk):
    out = desk.run("redact", "via http://user:pass@proxy.example.com:3128 and Authorization: Basic abc").stdout
    assert "user" not in out and "pass" not in out and "abc" not in out and "***@proxy.example.com" in out
    assert "Basic" not in out


def test_events_are_one_json_line_each_and_owner_only(desk):
    desk.run("event", "run-a", "setup", "s20-base", "abc", "end", "1", "failed at http://u:p@host/x")
    path = desk.root / "var/log/pai-desktop/events.jsonl"
    event = json.loads(path.read_text().splitlines()[0])
    assert event["ev"] == "end" and event["rc"] == 1 and "u:p" not in event["reason"]
    assert path.stat().st_mode & 0o777 == 0o600


def edh_ready(desk, **overrides):
    files = {"etc/environment": "EDH_BOOTSTRAP_ASSETS_FOLDER=/root/edh_bootstrap_i-0123456789abcdef0\n"
                                "EDH_CLUSTER_ID=edh-example\nEDH_VERSION=26.11.0\n",
             "proc/uptime": "1000.0 2000.0\n"}
    files.update(overrides)
    for name, text in files.items():
        path = desk.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(text)
    desk.stub("cloud-init", "status: done")
    desk.stub("pgrep", rc=1)
    desk.stub("crontab", rc=1)
    desk.stub("systemctl", "running")
    desk.stub("nvidia-smi", "GPU 0: NVIDIA L40S (UUID: GPU-00000000-0000-0000-0000-000000000000)")


@pytest.mark.parametrize("setup,reason", [
    ({}, ""),
    ({"etc/environment": "EDH_CLUSTER_ID=edh-example\n"}, "not reached its setup stage"),
    ({"etc/environment": "EDH_BOOTSTRAP_ASSETS_FOLDER=/root/edh_bootstrap_i-00000000000000001\nEDH_CLUSTER_ID=edh-example\n"},
     "not reached its setup stage"),
    ({"root/.soca_reboot_required.txt": "yes"}, "waits for a reboot"),
    ({"etc/systemd/system/edh-final-reboot-run-once.service": "[Unit]\n"}, "final reboot is pending"),
    ({"opt/edh/edh-example/cluster_node_bootstrap/.edh_dcv_session_ready_pending": ""}, "not published the desktop"),
    ({"etc/environment": "EDH_BOOTSTRAP_ASSETS_FOLDER=/root/edh_bootstrap_i-0123456789abcdef0\n"
                         "EDH_CLUSTER_ID=edh-example\nEDH_VERSION=27.1.0\n", "proc/uptime": "100.0 50.0\n"},
     "not the release PAI was tested with"),
])
def test_the_edh_bootstrap_predicate(desk, setup, reason):
    edh_ready(desk, **setup)
    state = json.loads(desk.run("edh-state", "i-0123456789abcdef0", "edh-example", "1", "26.11.0").stdout)
    assert state["state"] == ("done" if not reason else "waiting") and reason in state["reason"]


@pytest.mark.parametrize("stub,reason", [
    (("cloud-init", "status: running"), "cloud-init is still running"),
    (("pgrep", "4242 /bin/bash /root/edh_bootstrap_i-0123456789abcdef0/03_setup_post_reboot.sh"), "scripts are running"),
    (("crontab", "@reboot /bin/bash /root/edh_bootstrap_x/03_setup_post_reboot.sh"), "post-reboot stage"),
    (("systemctl", "starting"), "still starting"),
    (("nvidia-smi", "", ), "GPU driver does not answer"),
])
def test_the_edh_bootstrap_predicate_reads_the_running_system(desk, stub, reason):
    edh_ready(desk)
    desk.stub(stub[0], *(stub[1:2] if stub[1] else ()), rc=0 if stub[1] else 9)
    state = json.loads(desk.run("edh-state", "i-0123456789abcdef0", "edh-example", "1", "26.11.0").stdout)
    assert state["state"] == "waiting" and reason in state["reason"]


APT_OK = """NOTE: This is only a simulation!
Inst git-lfs (3.4.1-1ubuntu0.2 Ubuntu:24.04/noble-updates [amd64])
Inst linux-libc-dev [6.8.0-49.49] (6.8.0-51.52 Ubuntu:24.04/noble-updates, Ubuntu:24.04/noble-security [amd64])
Inst nvidia-container-toolkit (1.20.3-1 nvidia.github.io [amd64])
Inst libsystemd0 [255.4-1ubuntu8.4] (255.4-1ubuntu8.5 Ubuntu:24.04/noble-updates [amd64])
Conf git-lfs (3.4.1-1ubuntu0.2 Ubuntu:24.04/noble-updates [amd64])
"""


@pytest.mark.parametrize("line,refused", [
    ("Remv nvidia-utils-595 [595.58.03-0ubuntu1]", "nvidia-utils-595 would be removed"),
    ("Purg snapd [2.66]", "snapd would be removed"),
    ("Inst libnvidia-gl-595 (595.58.03-0ubuntu1 Ubuntu:24.04/noble-updates [amd64])", "libnvidia-gl-595 would be installed"),
    ("Inst libgl1 [1.7.0-1build1] (1.7.0-1ubuntu1 Ubuntu:24.04/noble-updates [amd64])", "libgl1 would be changed"),
    ("Inst linux-image-6.17.0-1020-aws (6.17.0-1020.20 Ubuntu:24.04/noble-updates [amd64])", "linux-image-6.17.0-1020-aws"),
    ("Inst nvidia-dkms-595 (595.58.03 Ubuntu:24.04/noble-updates [amd64])", "nvidia-dkms-595"),
    ("Inst gdm3 [46.0] (46.2 Ubuntu:24.04/noble-updates [amd64])", "gdm3"),
    ("Inst systemd [255.4-1ubuntu8] (255.4-1ubuntu8.5 Docker CE:noble [amd64])", "not from Ubuntu 24.04"),
])
def test_the_apt_guard_refuses_changes_to_protected_packages(desk, line, refused):
    assert desk.run("apt-guard", stdin=APT_OK).returncode == 0
    result = desk.run("apt-guard", stdin=APT_OK + line + "\n")
    assert result.returncode == 1 and refused in result.stdout


def test_the_apt_guard_reports_allowed_updates_and_never_lets_a_kernel_change_through(desk):
    result = desk.run("apt-guard", stdin=APT_OK)
    assert "allowed update of libsystemd0" in result.stdout
    kernel = APT_OK + "Inst linux-image-6.17.0-1020-aws (6.17.0-1020.20 Ubuntu:24.04/noble-updates [amd64])\nInst dkms (3.0.11 Ubuntu:24.04/noble [all])\n"
    refused = desk.run("apt-guard", stdin=kernel)
    assert refused.returncode == 1 and "linux-image-6.17.0-1020-aws" in refused.stdout and "dkms" in refused.stdout
    # There is no exception any more: no PAI document may change the kernel or EDH's driver.
    assert desk.run("apt-guard", "--kernel", stdin=kernel).returncode == 2


def test_subordinate_ids_are_one_range_per_uid_and_never_overlap(desk):
    for name in ("subuid", "subgid"):
        (desk.root / "etc" / name).write_text("ubuntu:100000:65536\njdoe:5000000:65536\n5002:7000000:65536\n")
    start = 1048576 + (5002 - 5001) * 65536
    assert desk.run("subid", "jdoe", "5002", start, 65536, "/etc/subuid", "/etc/subgid").returncode == 0
    for name in ("subuid", "subgid"):
        lines = (desk.root / "etc" / name).read_text().splitlines()
        assert lines == ["ubuntu:100000:65536", f"jdoe:{start}:65536"]
    before = (desk.root / "etc" / "subuid").read_text()
    assert desk.run("subid", "jdoe", "5002", start, 65536, "/etc/subuid").returncode == 0
    assert (desk.root / "etc" / "subuid").read_text() == before
    clash = desk.run("subid", "alice", "5003", 120000, 65536, "/etc/subuid")
    assert clash.returncode == 1 and "overlaps the range of ubuntu" in clash.stdout


def test_the_listener_audit_compares_with_the_baseline(desk, tmp_path):
    baseline = ('tcp LISTEN 0 4096 127.0.0.53%lo:53 0.0.0.0:* users:(("systemd-resolve",pid=1,fd=14))\n'
                'tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=2,fd=3))\n')
    saved = tmp_path / "listeners.json"
    desk.run("listen-save", saved, stdin=baseline)
    assert desk.run("listen-audit", saved, stdin=baseline).returncode == 0
    new = baseline + 'tcp LISTEN 0 5 127.0.0.1:8888 0.0.0.0:* users:(("python3",pid=3,fd=3))\n' \
                     'tcp LISTEN 0 5 [::]:8443 [::]:* users:(("unknown",pid=999999,fd=3))\n'
    result = desk.run("listen-audit", saved, stdin=new)
    assert result.returncode == 0 and "note listener tcp [::]:8443" in result.stdout and "8888" not in result.stdout


def test_the_team_settings_file_holds_only_what_is_set(desk):
    out = json.loads(desk.run("team-config", "edh-example", "https://edh.example.com", "", "/etc/pai/edh-ca.pem", "").stdout)
    assert out["edh"] == {"clusterId": "edh-example", "endpoint": "https://edh.example.com", "caBundle": "/etc/pai/edh-ca.pem"}


def test_gl_and_x_file_hashes_detect_changes(desk, tmp_path):
    vendor = desk.root / "usr/share/glvnd/egl_vendor.d/10_nvidia.json"
    vendor.parent.mkdir(parents=True)
    vendor.write_text("{}")
    saved = tmp_path / "gl.json"
    desk.run("gl-save", saved)
    assert desk.run("gl-compare", saved).returncode == 0
    (vendor.parent / "50_mesa.json").write_text("{}")
    result = desk.run("gl-compare", saved)
    assert result.returncode == 1 and "50_mesa.json" in result.stdout


def test_status_is_one_valid_json_line_and_the_public_snapshot_is_world_readable(desk):
    desk.run("marker-put", "stages", "base", "rev-base", "run-a")
    desk.run("marker-put", "stages", "isaacsim", "rev-old", "run-a")
    desk.lease()
    result = desk.run("status", "1", PAI_EXPECT="base=rev-base isaacsim=rev-new pai=rev-pai",
                      PAI_EXPECT_ADDONS="ros2=rev-ros2", PAI_RELEASE="1", PAI_SETUP_REV="setup-rev", S_GPU="1",
                      S_DRIVER="595.58.03", S_MIN="580", S_TESTED="595", S_EDH='{"state":"done","reason":"","version":"26.11.0"}',
                      S_FREE="143", S_OWNER="jdoe")
    lines = result.stdout.splitlines()
    assert result.returncode == 0 and len(lines) == 1 and len(lines[0]) <= 8000
    status = json.loads(lines[0])
    assert status["schema"] == "pai.desktop.status/1" and status["gpu"]["ok"] is True
    assert {k: v["state"] for k, v in status["stages"].items()} == {"base": "done", "isaacsim": "stale", "pai": "missing"}
    assert status["addons"]["ros2"]["state"] == "missing" and status["job"]["run"] == "run-a"
    snapshot = desk.root / "var/lib/pai-desktop-public/status.json"
    assert json.loads(snapshot.read_text()) == status and snapshot.stat().st_mode & 0o777 == 0o644
    assert snapshot.parent.stat().st_mode & 0o777 == 0o755


def test_the_finish_summary_names_every_stage_and_closes_the_run(desk):
    desk.run("run-new", "run-a", "setup", "setup", "r1", "1", "i-0123456789abcdef0", "jdoe", "desktop")
    desk.run("run-step", "run-a", "s20-base", "base", "skipped", "0")
    desk.run("run-step", "run-a", "s30-isaacsim", "isaacsim", "failed", "1", "refusing to install: digest")
    desk.run("run-step", "run-a", "s50-containers", "containers", "ok", "0")
    summary = json.loads(desk.run("summary", "run-a", " ".join(SETUP_STAGES)).stdout)
    assert summary["result"] == "failed" and summary["failed_step"] == "s30-isaacsim"
    assert summary["stages"] == {"base": "skipped", "isaacsim": "failed", "isaaclab": "not-run", "containers": "ok",
                                 "pai": "not-run"}
    assert "run the same command again" in summary["next"]
    assert desk.run("run-get", "run-a", "state").stdout.strip() == "failed"


def test_cancel_without_a_job_and_for_a_waiting_job(desk):
    assert json.loads(desk.run("cancel", "current").stdout)["state"] == "none"
    (desk.state / "queue" / "run-b.json").write_text(json.dumps(
        {"run": "run-b", "kind": "setup", "doc": "setup", "pid": os.getpid(), "pid_start": "", "heartbeat": time.time()}))
    result = json.loads(desk.run("cancel", "current").stdout)
    assert result == {"cancelled": True, "run": "run-b", "state": "queued",
                      "detail": "the waiting job stops within 10 seconds"}
    assert (desk.state / "runs" / "run-b.cancel").exists()
    assert json.loads(desk.run("cancel", "run-zzz").stdout)["detail"].endswith("is not known on this desktop")


@pytest.mark.skipif(not LINUX, reason="needs /proc")
def test_cancel_stops_the_running_step_and_its_descendants(desk):
    step = subprocess.Popen(["sh", "-c", "sleep 300 & sleep 300; wait"])
    time.sleep(0.5)
    desk.lease(pid=step.pid)
    result = json.loads(desk.run("cancel", "current").stdout)
    assert result["cancelled"] and result["state"] == "running"
    assert step.wait(timeout=15) is not None


def test_logs_show_the_tail_of_a_step_log_without_escape_sequences(desk):
    folder = desk.root / "var/log/pai-desktop/runs/run-a"
    folder.mkdir(parents=True)
    (folder / "s20-base.log").write_text("".join(f"line {i} \x1b[31mred\x1b[0m\n" for i in range(500)))
    out = desk.run("logs", "s20-base", "last", "3").stdout.splitlines()
    header = json.loads(out[0])
    assert header["run"] == "run-a" and header["found"] and out[1:] == [f"line {i} red" for i in (497, 498, 499)]
    assert json.loads(desk.run("logs", "s99-finish", "run-a", "5").stdout)["found"] is False


def test_prune_keeps_the_last_runs_and_waits_for_running_jobs(desk):
    for i in range(25):
        path = desk.state / "runs" / f"run-{i:02d}.json"
        path.write_text("{}")
        os.utime(path, (1000 + i, 1000 + i))
        (desk.root / "var/log/pai-desktop/runs" / f"run-{i:02d}").mkdir()
    desk.lease()
    desk.run("prune", "20", "lib-a")
    assert len(list((desk.state / "runs").glob("*.json"))) == 25
    (desk.state / "lease.json").unlink()
    desk.run("prune", "20", "lib-a")
    left = sorted(p.stem for p in (desk.state / "runs").glob("*.json"))
    assert left == [f"run-{i:02d}" for i in range(5, 25)]
    assert not (desk.root / "var/log/pai-desktop/runs/run-00").exists()


def test_unknown_helper_commands_fail_cleanly(desk):
    assert desk.run("no-such-command").returncode == 2
    assert desk.run("marker-get").returncode == 2


# ------------------------------------------------------------------------------------------------ bash behaviour

@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_the_prelude_checks_every_parameter_and_site_value_again(rendered, tmp_path):
    good = {"SSM_RunId": "pai-20261218091522-4c1d9e", "SSM_Stages": "all", "SSM_Mode": "repair", "SSM_Smoke": "no",
            "SSM_AcceptEula": "no"}
    command_dir = tmp_path / "orchestration" / "1a2b3c4d-0000-4000-8000-00000000abcd" / "s00-prepare"
    command_dir.mkdir(parents=True)

    def run(block=rendered.blocks["setup"], **env):
        script = tmp_path / "params.sh"
        script.write_text(block + rendered.library + 'pai_params\npai_run_init\necho "run=$PAI_RUN_ID mode=$PAI_MODE"\n')
        return subprocess.run([shutil.which("bash"), str(script)], capture_output=True, text=True, timeout=60,
                              cwd=command_dir, env={"PATH": os.environ["PATH"], **env})

    assert run(**good).stdout.strip() == "run=pai-20261218091522-4c1d9e mode=repair"
    assert run(**{**good, "SSM_RunId": "manual"}).stdout.strip() == "run=manual-1a2b3c4d0000 mode=repair"
    for name, value in (("SSM_RunId", "../etc"), ("SSM_Mode", "remove"), ("SSM_Stages", "base;id"), ("SSM_Smoke", "1")):
        result = run(**{**good, name: value})
        assert result.returncode == 64 and "FATAL: parameter" in result.stdout, (name, result.stdout)
    missing = run(**{k: v for k, v in good.items() if k != "SSM_Mode"})
    assert missing.returncode == 64 and "SSM Agent 3.3.2746.0" in missing.stdout
    tampered = rendered.blocks["setup"].replace("SITE_CLUSTER_ID='edh-example'", "SITE_CLUSTER_ID='edh-x;id'")
    result = run(block=tampered, **good)
    assert result.returncode == 64 and "site value CLUSTER_ID is not valid" in result.stdout


def test_prepare_checks_the_release_floor_before_it_writes_anything():
    text = code_lines_text((DESKTOP / "steps" / "00-prepare.sh").read_text())
    order = ["pai_target", "pai_release_floor", "pai_install_runtime", "pai_py run-new", "pai_step_start",
             "pai_py lease-acquire"]
    assert [text.index(step) for step in order] == sorted(text.index(step) for step in order)


@pytest.mark.skipif(shutil.which("bash") is None or os.geteuid() == 0, reason="needs bash and a non-root caller")
def test_a_retired_document_version_installs_nothing_and_leaves_no_run_record(rendered, tmp_path):
    root = tmp_path / "root"
    files = {"etc/os-release": 'ID=ubuntu\nVERSION_ID="24.04"\n', "imds/meta-data/instance-id": "i-0123456789abcdef0",
             "imds/meta-data/placement/region": "eu-west-1", "imds/meta-data/services/domain": "amazonaws.com",
             "imds/meta-data/tags/instance/edh:ClusterId": "edh-example",
             "imds/meta-data/tags/instance/edh:NodeType": "dcv_node", "imds/meta-data/tags/instance/edh:JobOwner": "jdoe"}
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    # The prelude sets its own PATH, so the stubs are functions: the settings parameter names a floor above this
    # release (1), as after a security fix in release 5; uname reports an x86_64 machine.
    stubs = ("aws() { echo '{\"schema\": \"pai.edh.desktop-software/1\", \"min_release\": 5}'; }\n"
             'uname() { if [[ $1 == -m ]]; then echo x86_64; else command uname "$@"; fi; }\n')
    params = ("SSM_RunId=pai-20261218091522-4c1d9e SSM_Stages=all SSM_Mode=install SSM_Smoke=no "
              "SSM_AcceptEula=no\n")
    script = tmp_path / "prepare.sh"
    script.write_text(rendered.blocks["setup"] + rendered.library + stubs + params
                      + (DESKTOP / "steps" / "00-prepare.sh").read_text())
    result = subprocess.run([shutil.which("bash"), str(script)], capture_output=True, text=True, timeout=60,
                            env={"PATH": os.environ["PATH"], "PAI_DESKTOP_TEST": "1", "PAI_DESKTOP_ROOT": str(root)})
    assert result.returncode == 65 and "is retired; the minimum is 5" in result.stdout, (result.stdout, result.stderr)
    state = root / "var" / "lib" / "pai-desktop"
    # No run record (so no later step and no finish step of this version acts), no runtime, no raised high-water mark.
    assert not list(state.glob("runs/*.json")) and not list(state.glob("lib/*.sh"))
    assert not (state / "release-hwm").exists()


@pytest.mark.skipif(shutil.which("bash") is None or os.geteuid() == 0, reason="needs bash and a non-root caller")
@pytest.mark.parametrize("tags,mode,expected", [
    ({"edh:ClusterId": "edh-example", "edh:NodeType": "dcv_node", "edh:JobOwner": "jdoe"}, "install", "desktop jdoe"),
    ({"edh:ClusterId": "edh-other", "edh:NodeType": "dcv_node", "edh:JobOwner": "jdoe"}, "install", 65),
    ({"edh:ClusterId": "edh-example", "edh:NodeType": "login_node", "edh:JobOwner": "jdoe"}, "install", 65),
    ({"edh:ClusterId": "edh-example", "edh:NodeType": "dcv_node", "edh:JobOwner": "jdoe", "edh:pool_id": "p1"}, "install", 65),
    ({"edh:ClusterId": "edh-example", "edh:NodeType": "dcv_node", "edh:JobOwner": "Bad Owner"}, "install", 65),
    ({"edh:ClusterId": "edh-example", "edh:NodeType": "dcv_node", "edh:JobOwner": "jdoe"}, "bake", 65),
    ({"pai:image-builder": "true"}, "bake", "builder "),
    ({"pai:image-builder": "true"}, "install", 65),
])
def test_the_target_check_reads_edh_tags_from_instance_metadata(rendered, tmp_path, tags, mode, expected):
    root = tmp_path / "root"
    files = {"etc/os-release": 'ID=ubuntu\nVERSION_ID="24.04"\n', "imds/meta-data/instance-id": "i-0123456789abcdef0",
             "imds/meta-data/placement/region": "eu-west-1", "imds/meta-data/services/domain": "amazonaws.com"}
    # The scratch IMDS lists the tag folder for meta-data/tags/instance (the real one answers both paths).
    files.update({f"imds/meta-data/tags/instance/{k}": v for k, v in tags.items()})
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    script = tmp_path / "target.sh"
    # The prelude sets its own PATH, so uname is a function: the check needs an x86_64 machine.
    uname = 'uname() { if [[ $1 == -m ]]; then echo x86_64; else command uname "$@"; fi; }\n'
    script.write_text(rendered.blocks["setup"] + rendered.library + uname + f"PAI_MODE={mode}\npai_target\n"
                      'echo "$PAI_ON $PAI_OWNER"\n')
    result = subprocess.run([shutil.which("bash"), str(script)], capture_output=True, text=True, timeout=60,
                            env={"PATH": os.environ["PATH"], "PAI_DESKTOP_TEST": "1", "PAI_DESKTOP_ROOT": str(root)})
    if isinstance(expected, int):
        assert result.returncode == expected and "FATAL" in result.stdout
    else:
        assert result.returncode == 0 and result.stdout.strip() == expected.strip()


def _owner_trees(rendered, tmp_path, *, on="desktop", owned=False, prepared=False, outside=False):
    """Run s70-owner-trees in a scratch root, with the file operations it makes as root replaced by loggers."""
    root = (tmp_path / "root").resolve()
    trees = {"isaacsim": "6.2.0.0", "isaaclab": "v3.0.0-0123abcd"}
    for folder, version in trees.items():
        tree = root / "opt" / folder / version
        tree.mkdir(parents=True)
        if owned:
            (tree / ".owned").write_text("")
        target = root / "etc" if (outside and folder == "isaacsim") else tree
        target.mkdir(parents=True, exist_ok=True)
        (root / "opt" / folder / "current").symlink_to(target)
    state = root / "var" / "lib" / "pai-desktop"
    state.mkdir(parents=True)
    if prepared:
        (state / "image-prepared.json").write_text("{}")
    stubs = ("pai_enter() { :; }\n"
             "pai_owner_ids() { PAI_UID=4242; PAI_GID=4243; }\n"
             'pai_tree_root() { echo "CALL tree_root $1"; }\n'
             'chown() { echo "CALL chown $*"; }\n'
             # The tree counts as the owner's when it holds .owned; find reports a foreign file otherwise.
             'find() { [[ -e $1/.owned ]] || echo "$1/foreign"; }\n'
             f"PAI_ON={on} PAI_OWNER=jdoe PAI_MODE=install\n")
    script = tmp_path / "owner-trees.sh"
    script.write_text(rendered.library + stubs + (DESKTOP / "steps" / "70-owner-trees.sh").read_text())
    result = subprocess.run([shutil.which("bash"), str(script)], capture_output=True, text=True, timeout=60,
                            env={"PATH": os.environ["PATH"], "PAI_DESKTOP_TEST": "1", "PAI_DESKTOP_ROOT": str(root)})
    calls = [line[5:] for line in result.stdout.splitlines() if line.startswith("CALL ")]
    return result, calls, root, trees


@pytest.mark.skipif(shutil.which("bash") is None or os.geteuid() == 0, reason="needs bash and a non-root caller")
def test_the_owner_trees_step_hands_over_each_tree_root_first(rendered, tmp_path):
    result, calls, root, trees = _owner_trees(rendered, tmp_path)
    assert result.returncode == 0, (result.stdout, result.stderr)
    expected = []
    for folder, version in trees.items():
        tree = root / "opt" / folder / version
        expected += [f"tree_root {tree}", f"chown -R 4242:4243 {tree}"]
    assert calls == expected


@pytest.mark.skipif(shutil.which("bash") is None or os.geteuid() == 0, reason="needs bash and a non-root caller")
@pytest.mark.parametrize("case", [{"owned": True}, {"on": "builder"}, {"prepared": True}])
def test_the_owner_trees_step_leaves_owned_trees_builders_and_bake_desktops_alone(rendered, tmp_path, case):
    """An owned tree is left as it is; an image builder and a desktop prepared for a bake keep root's trees."""
    result, calls, _, _ = _owner_trees(rendered, tmp_path, **case)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert calls == []
    if not case.get("owned"):
        assert "the Isaac trees stay root-owned" in result.stdout


@pytest.mark.skipif(shutil.which("bash") is None or os.geteuid() == 0, reason="needs bash and a non-root caller")
def test_the_owner_trees_step_refuses_a_current_link_outside_its_folder(rendered, tmp_path):
    result, calls, _, _ = _owner_trees(rendered, tmp_path, outside=True)
    assert result.returncode != 0 and "points outside its folder" in result.stdout + result.stderr
    assert not [c for c in calls if "isaacsim" in c or "/etc" in c]


def test_verify_checks_the_owner_by_uid_and_keeps_bake_desktops_root_owned():
    steps = json.loads((DESKTOP / "catalog.json").read_text())["documents"]["setup"]["steps"]
    names = [s["name"] for s in steps]
    assert names.index("s60-pai") < names.index("s70-owner-trees") < names.index("s90-verify")
    assert next(s for s in steps if s["name"] == "s70-owner-trees")["kind"] == "always"
    verify = code_lines_text((DESKTOP / "steps" / "90-verify.sh").read_text())
    guard = 'if [[ $PAI_ON == desktop && ! -f $PAI_STATE/image-prepared.json ]]; then'
    assert guard in verify and verify.index(guard) < verify.index("tree_uid=$PAI_UID tree_owner=$PAI_OWNER")
    loop = verify[verify.index("for link in /opt/isaacsim/current /opt/isaaclab/current; do"):]
    # Inside the loop over both current links: by UID, with find's failure reported instead of hidden.
    assert '! -uid "$tree_uid" ! -type l -print -quit) || { echo "cannot check $link"; return 1; }' in loop
    assert "-user \"$tree_owner\"" not in verify
    # EDH's DCV agent is a compute process while someone is connected: the smoke test's idle check ignores it.
    assert "--query-compute-apps=process_name --format=csv,noheader | grep -vc dcvagent || true)" in verify
    # The smoke account downloads Isaac Lab's assets into its own home, never into the owner's /tmp folders.
    assert 'HOME="$smoke_home" TMPDIR="$smoke_home" USER="$PAI_SMOKE_USER"' in verify