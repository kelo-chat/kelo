"""Supply-chain pin tests for GitHub Actions, compose.yml, and Dockerfiles.

Pure file-reading checks (no network) ensuring third-party actions are pinned to
full 40-hex commit SHAs with tag comments, third-party compose images carry
sha256 digests, and Dockerfile base images are pinned by sha256 digest.
"""

from __future__ import annotations

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]

USES_RE = re.compile(r"^\s*-?\s*uses:\s*(\S+)(.*)$")
SHA_REF_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(/[A-Za-z0-9_./-]+)?@[0-9a-f]{40}$")
TAG_COMMENT_RE = re.compile(r"#\s*v\d+")
DIGEST_RE = re.compile(r"^.+@sha256:[0-9a-f]{64}$")
COMPOSE_IMAGE_RE = re.compile(r"^\s*image:\s*(\S+)")
DOCKER_ARG_RE = re.compile(r"^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)=(.+?)\s*$")
DOCKER_FROM_RE = re.compile(
    r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+[Aa][Ss]\s+([A-Za-z0-9_.-]+))?",
)
DOCKER_COPY_FROM_RE = re.compile(r"^\s*COPY\s+(?:\S+\s+)*?--from=(\S+)")


def test_every_action_is_pinned_to_a_commit_sha() -> None:
    """Every third-party workflow `uses:` must name a 40-hex commit SHA and `# v...` tag comment."""
    workflows_dir = ROOT / ".github" / "workflows"
    workflow_files = sorted(workflows_dir.glob("*.yml"))
    assert workflow_files, "expected at least one workflow file under .github/workflows/"

    bad: list[str] = []
    for wf in workflow_files:
        rel = wf.relative_to(ROOT)
        text = wf.read_text(encoding="utf-8")
        found_uses = 0
        has_jobs = bool(re.search(r"^jobs:\s*$", text, re.MULTILINE))

        for lineno, line in enumerate(text.splitlines(), 1):
            m = USES_RE.match(line)
            if not m:
                continue
            found_uses += 1
            ref, rest = m.group(1), m.group(2)
            if ref.startswith("./"):
                continue
            if ref.startswith("docker://"):
                if not DIGEST_RE.match(ref):
                    bad.append(f"{rel}:{lineno} {ref}")
                continue
            if not SHA_REF_RE.fullmatch(ref) or not TAG_COMMENT_RE.search(rest):
                bad.append(f"{rel}:{lineno} {ref}{rest.rstrip()}")

        if has_jobs:
            assert found_uses > 0, f"{rel} defines jobs: but no uses: lines were matched"

    assert not bad, "Unpinned GitHub Actions:\n" + "\n".join(bad)


# An image whose digest goes in at the release step, together with the new compose fingerprint in releases/compose-hashes.json
# (tests/test_setup_files.py lists only shipped composes). Exact string: a version change must be pinned or listed again.
# Kelo Bot 2026-12-01 (p-ci-pins, choice c). The verified digest is recorded in progress/p-ci-pins.md.
DIGEST_AT_RELEASE = {"caddy:2.8.4-alpine"}


def test_every_third_party_compose_image_has_a_digest() -> None:
    """Every third-party `image:` in the root compose.yml must include a sha256 digest (except one listed in DIGEST_AT_RELEASE)."""
    compose_path = ROOT / "compose.yml"
    third_party_images: list[str] = []
    bad: list[str] = []

    for lineno, line in enumerate(compose_path.read_text(encoding="utf-8").splitlines(), 1):
        m = COMPOSE_IMAGE_RE.match(line)
        if not m:
            continue
        image = m.group(1).strip("\"'")
        if image.startswith("${"):
            continue
        third_party_images.append(image)
        if not DIGEST_RE.match(image) and image not in DIGEST_AT_RELEASE:
            bad.append(f"compose.yml:{lineno} {image}")

    assert third_party_images, "expected at least one third-party image in compose.yml"
    assert not bad, "Compose images missing sha256 digest:\n" + "\n".join(bad)


def test_every_dockerfile_base_image_has_a_digest() -> None:
    """Every external Dockerfile base image and every `COPY --from=<external image>` (or its ARG default) must include a sha256 digest."""
    dockerfiles = sorted(
        [
            *(ROOT / "docker").glob("*.Dockerfile"),
            ROOT / "docker" / "android" / "Dockerfile",
            ROOT / "apps" / "android" / "reproducible" / "Dockerfile",
        ],
    )
    assert dockerfiles, "expected Dockerfiles to check"

    bad: list[str] = []
    for df in dockerfiles:
        rel = df.relative_to(ROOT)
        args: dict[str, str] = {}
        stages: set[str] = set()
        external_count = 0

        for lineno, line in enumerate(df.read_text(encoding="utf-8").splitlines(), 1):
            arg_m = DOCKER_ARG_RE.match(line)
            if arg_m:
                args[arg_m.group(1)] = arg_m.group(2).strip("\"'")
                continue

            copy_m = DOCKER_COPY_FROM_RE.match(line)
            if copy_m:
                ref = copy_m.group(1)
                if ref.isdigit() or ref in stages:   # a stage of this file, or a stage index
                    continue
                external_count += 1
                resolved = ref
                if ref.startswith("${") and ref.endswith("}"):
                    resolved = args.get(ref[2:-1], "")
                if not DIGEST_RE.match(resolved):
                    bad.append(f"{rel}:{lineno} COPY --from={ref}" + (f" (default={resolved!r})" if resolved != ref else ""))
                continue

            from_m = DOCKER_FROM_RE.match(line)
            if not from_m:
                continue
            ref, stage = from_m.group(1), from_m.group(2)
            if stage:
                stages.add(stage)
            if ref in stages or ref == "scratch":
                continue

            external_count += 1
            resolved = ref
            if ref.startswith("${") and ref.endswith("}"):
                var_name = ref[2:-1]
                resolved = args.get(var_name, "")
            if not DIGEST_RE.match(resolved):
                bad.append(f"{rel}:{lineno} {ref}" + (f" (default={resolved!r})" if resolved != ref else ""))

        assert external_count > 0, f"{rel} matched no external FROM lines"

    assert not bad, "Dockerfile base images missing sha256 digest:\n" + "\n".join(bad)


INSTALLER_RE = re.compile(r"^\s*-?\s*uses:\s*sigstore/cosign-installer@\S+\s*#\s*v(\d+)")
UPDATER_COSIGN_RE = re.compile(r"^\s*ARG\s+COSIGN=\S*/cosign:v(\d+)\.")
COSIGN_RELEASE_RE = re.compile(r"""^\s*cosign-release:\s*['"]?v(\d+)\.\d+\.\d+['"]?\s*(#.*)?$""")


def test_release_images_signs_with_the_cosign_major_the_updater_verifies_with() -> None:
    """cosign 3 signs in the new bundle format and writes no legacy `sha256-<digest>.sig` tag, which the updater's cosign 2 needs.

    The installer's own default follows its major (v4 installs cosign 3), so the step must name `cosign-release:` itself.
    """
    updater = (ROOT / "docker" / "updater.Dockerfile").read_text(encoding="utf-8").splitlines()
    updater_majors = [int(m.group(1)) for line in updater if (m := UPDATER_COSIGN_RE.match(line))]
    assert len(updater_majors) == 1, "expected one `ARG COSIGN=...cosign:vX.Y.Z` in docker/updater.Dockerfile"

    lines = (ROOT / ".github" / "workflows" / "release-images.yml").read_text(encoding="utf-8").splitlines()
    installers = [i for i, line in enumerate(lines) if INSTALLER_RE.match(line)]
    assert len(installers) == 1, "expected one sigstore/cosign-installer step in release-images.yml"
    start = installers[0]
    installer_major = int(INSTALLER_RE.match(lines[start]).group(1))
    indent = len(lines[start]) - len(lines[start].lstrip())
    release_major = None
    for line in lines[start + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break   # the next step
        if m := COSIGN_RELEASE_RE.match(line):
            release_major = int(m.group(1))
    # no input = the installer's default, which is cosign `installer major - 1` (v4 -> cosign 3)
    effective = release_major if release_major is not None else installer_major - 1
    assert effective == updater_majors[0], (
        f"release-images.yml signs with cosign {effective} but the updater verifies with cosign {updater_majors[0]}; "
        "set `with: cosign-release: 'v<updater major>.x.y'` on the cosign-installer step"
    )


def test_release_images_fails_when_the_legacy_signature_tag_is_missing() -> None:
    text = (ROOT / ".github" / "workflows" / "release-images.yml").read_text(encoding="utf-8")
    assert 'LEGACY_TAG="${DIGEST/:/-}.sig"' in text
    assert 'imagetools inspect "$REGISTRY/${{ matrix.name }}:$LEGACY_TAG"' in text
