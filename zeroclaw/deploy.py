"""Stage 2: install and configure ZeroClaw in the container. Run on the LXD host."""

import io
import json
from hashlib import sha256

from pyinfra import host
from pyinfra.api import QuoteString, StringCommand
from pyinfra.facts.files import File, Sha256File
from pyinfra.operations import files, server, systemd

import settings
from helpers import (
    chat_test_wanted,
    enable_linger,
    read_api_key,
    wait_for_url,
)

# Checked before the settings imports below: a hermes variant has no ZEROCLAW_INSTALL_URL.
if settings.AGENT != "zeroclaw":
    raise RuntimeError("zeroclaw/deploy.py needs AGENT_VARIANT=zeroclaw/<name>")
if host.state.config.DIFF:
    raise RuntimeError(
        "--diff would print the API key file contents; re-run without --diff"
    )

from settings import (
    BASE_URL,
    CONTEXT_LENGTH,
    DASHBOARD_PORT,
    MEMORY_EMBEDDING_DIMENSIONS,
    MEMORY_EMBEDDING_MODEL,
    MODEL,
    SANDBOX_BACKEND,
    SSH_USER,
    ZEROCLAW_INSTALL_URL,
)
from zeroclaw.helpers import (
    apply_settings_commands,
    config_toml,
    embedder_dir,
    embedder_port,
    embedder_unit_text,
    stamp_text,
    workspace_path,
)

HOME = f"/home/{SSH_USER}"
ZC = f"{HOME}/.cargo/bin/zeroclaw"
ZC_DIR = f"{HOME}/.zeroclaw"
UNIT = "zeroclaw.service"
CONFIG = f"{ZC_DIR}/config.toml"
KEYFILE = f"{ZC_DIR}/.api-key"
STAMP = f"{ZC_DIR}/.deploy-settings"
EMBEDDER = embedder_dir(SSH_USER)
EMBED_UNIT = "zeroclaw-embedder.service"
EMBED_PORT = embedder_port(settings)

api_key = read_api_key(BASE_URL, MODEL, CONTEXT_LENGTH)

stamp = stamp_text(settings, api_key)
# The stamp records what was applied and is written only after a
# successful restart (below), so this compare sees any change that an
# earlier interrupted run left unapplied.
needs_apply = (
    host.get_fact(Sha256File, path=STAMP) != sha256(stamp.encode()).hexdigest()
)

install = None
if host.get_fact(File, path=ZC) is None:
    install = server.shell(
        name="Run the ZeroClaw installer",
        commands=[
            StringCommand(
                "curl -fsSL",
                QuoteString(ZEROCLAW_INSTALL_URL),
                "| sh -s -- --prebuilt --skip-quickstart --no-modify-path && test -x",
                QuoteString(ZC),
            )
        ],
    )

files.directory(name="Create ~/.zeroclaw", path=ZC_DIR, mode="700")
files.directory(
    name="Create agent workspace", path=workspace_path(settings), mode="700"
)

cfg = None
if host.get_fact(File, path=CONFIG) is None:
    cfg = files.put(
        name="Write first-run config",
        src=io.StringIO(config_toml(settings, api_key)),
        dest=CONFIG,
        mode="600",
    )

# Removed again by the apply step once the key is in config.toml.
files.put(
    name="Stage API key",
    src=io.StringIO(api_key),
    dest=KEYFILE,
    mode="600",
    _if=lambda: needs_apply,
)
server.shell(
    name="Apply ZeroClaw settings",
    commands=apply_settings_commands(ZC, settings, CONFIG, KEYFILE),
    _if=lambda: needs_apply,
)

if host.get_fact(File, path=f"{HOME}/.config/systemd/user/{UNIT}") is None:
    server.shell(
        name="Install ZeroClaw service",
        commands=[StringCommand(ZC, "service install")],
    )

# The installer ran with --no-modify-path; put zeroclaw on PATH for SSH logins.
files.line(
    name="Add ~/.cargo/bin to PATH in ~/.profile",
    path=f"{HOME}/.profile",
    line='export PATH="$HOME/.cargo/bin:$PATH"',
    escape_regex_characters=True,
)

# Linger starts the user manager at boot, so the gateway runs without a login.
enable_linger(SSH_USER)

# Runs only when memory.embedding_provider points at it on loopback.
if EMBED_PORT is not None:
    # The embedder must be up before ZeroClaw starts with memory.embedding_provider.
    if host.get_fact(File, path=f"{HOME}/.local/bin/uv") is None:
        server.shell(
            name="Install uv",
            commands=[
                StringCommand(
                    "curl -LsSf", QuoteString("https://astral.sh/uv/install.sh"), "| sh"
                )
            ],
        )

    files.directory(name="Create embedder directory", path=EMBEDDER)
    embedder_files = [
        files.put(
            name="Upload embedder server",
            src="zeroclaw/embedder/server.py",
            dest=f"{EMBEDDER}/server.py",
        ),
        files.put(
            name="Upload embedder pyproject",
            src="zeroclaw/embedder/pyproject.toml",
            dest=f"{EMBEDDER}/pyproject.toml",
        ),
        files.put(
            name="Install embedder service",
            src=io.StringIO(embedder_unit_text(settings)),
            dest=f"{HOME}/.config/systemd/user/{EMBED_UNIT}",
        ),
    ]
    server.shell(
        name="Sync embedder environment",
        commands=[
            StringCommand("$HOME/.local/bin/uv sync --project", QuoteString(EMBEDDER))
        ],
    )
    server.shell(
        name=f"Prewarm embedder model and assert {MEMORY_EMBEDDING_DIMENSIONS} dims",
        commands=[
            StringCommand(
                "env",
                QuoteString(f"FASTEMBED_CACHE_PATH={EMBEDDER}/models"),
                "$HOME/.local/bin/uv run --project",
                QuoteString(EMBEDDER),
                "python -c",
                QuoteString(
                    "from fastembed import TextEmbedding; "
                    f"assert len(next(iter(TextEmbedding({MEMORY_EMBEDDING_MODEL!r})"
                    f".embed(['warmup'])))) == {MEMORY_EMBEDDING_DIMENSIONS}"
                ),
            )
        ],
    )
    systemd.service(
        name="Enable and start embedder",
        service=EMBED_UNIT,
        running=True,
        enabled=True,
        user_mode=True,
        daemon_reload=True,
    )
    server.shell(
        name="Restart embedder after file change",
        commands=[StringCommand("systemctl --user restart", QuoteString(EMBED_UNIT))],
        _if=lambda: any(op.did_change() for op in embedder_files),
    )
    server.shell(
        name="Check embedder endpoint",
        commands=[
            wait_for_url(EMBED_PORT, "/health"),
            StringCommand(
                "curl -sf -X POST",
                QuoteString(f"http://127.0.0.1:{EMBED_PORT}/v1/embeddings"),
                "-H",
                QuoteString("Content-Type: application/json"),
                "-d",
                QuoteString(
                    json.dumps({"model": MEMORY_EMBEDDING_MODEL, "input": ["warmup"]})
                ),
                "| python3 -c",
                QuoteString(
                    "import json,sys; d=json.load(sys.stdin); "
                    'assert d["data"][0]["index"] == 0 and '
                    f'len(d["data"][0]["embedding"]) == {MEMORY_EMBEDDING_DIMENSIONS}'
                ),
            ),
        ],
    )

systemd.service(
    name="Enable and start ZeroClaw",
    service=UNIT,
    running=True,
    enabled=True,
    user_mode=True,
)

server.shell(
    name="Restart ZeroClaw after settings change",
    commands=[StringCommand("systemctl --user restart", QuoteString(UNIT))],
    _if=lambda: needs_apply or (cfg is not None and cfg.did_change()),
)

# The key's hash is in the stamp, so a new LLAMA_API_KEY re-applies and restarts like a setting.
# The stamp is written last so it can never claim settings that were not applied and restarted.
files.put(
    name="Record deploy settings",
    src=io.StringIO(stamp),
    dest=STAMP,
    mode="600",
    _if=lambda: needs_apply,
)

server.shell(
    name="Wait for ZeroClaw gateway",
    commands=[wait_for_url(DASHBOARD_PORT, "/health")],
)

server.shell(
    name="Check zeroclaw status",
    commands=[StringCommand(ZC, "status --format exit-code")],
)


# In the Docker sandbox, uname -a shows a random container ID, not this hostname.
# The sandbox fails open, so a reply with this hostname means it did not engage.
# `zeroclaw agent` refuses while the service owns ~/.zeroclaw/data, so stop it for the
# test and always start it again. timeout 540 ends the agent before pyinfra's 600 s.
sandbox_check = (
    ""
    if SANDBOX_BACKEND == "none"
    else ' && ! printf %s "$out" | grep -qF "$(hostname)"'
)
server.shell(
    name="Agent tool-call test",
    commands=[
        StringCommand(
            "systemctl --user stop",
            QuoteString(UNIT),
            "; ( out=$( timeout 540",
            ZC,
            "agent -a main -m",
            QuoteString("Run uname -a in the shell and reply with its exact output."),
            "< /dev/null) && printf '%s\\n' \"$out\" >&2",
            '&& printf %s "$out" | grep -qF "$(uname -r)"' + sandbox_check,
            "); rc=$?; systemctl --user start",
            QuoteString(UNIT),
            "&& exit $rc",
        )
    ],
    _if=lambda: chat_test_wanted(install, host.data),
    _timeout=600,
)
