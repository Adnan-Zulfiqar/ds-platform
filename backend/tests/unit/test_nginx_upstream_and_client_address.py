"""The nginx edge: upstream re-resolution and whose address the limits count.

Two production defects are pinned here.

* 2026-12-22: the backend container was re-created on a new address and nginx
  answered 502 for about 12 hours, because ``server backend:8000;`` is resolved
  once, at start.
* Every visitor arrives through the Cloudflare Tunnel, so nginx saw the whole
  internet as the Docker gateway and its per-address limits were one bucket.

These tests read the configuration; they cannot run nginx. What they hold in
place was exercised against nginx 1.27.5 in throwaway containers when the
change was made (see the CHANGELOG entry). A regression here means one of the
lines that behaviour depends on has gone.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
NGINX_CONF = REPO_ROOT / "nginx" / "nginx.conf"
SERVER_CONF = REPO_ROOT / "nginx" / "conf.d" / "default.conf"
TEMPLATE = REPO_ROOT / "nginx" / "templates" / "tunnel_source.conf.template"
COMPOSE = REPO_ROOT / "docker-compose.yml"


def _directives(path: Path) -> str:
    """The file with comments removed, so prose cannot satisfy an assertion."""
    lines = (line.split("#", 1)[0] for line in path.read_text(encoding="utf-8").splitlines())
    return "\n".join(line for line in lines if line.strip())


def _block(text: str, opener: str) -> str:
    """The body of the first brace block that starts with ``opener``."""
    start = text.index(opener)
    return text[text.index("{", start) + 1 : text.index("}", start)]


def _nginx_service() -> dict[str, Any]:
    document = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    service: dict[str, Any] = document["services"]["nginx"]
    return service


@pytest.mark.parametrize(
    ("upstream", "target"),
    [("backend_upstream", "backend:8000"), ("frontend_upstream", "frontend:3000")],
)
class TestUpstreamsFollowARecreatedContainer:
    def test_the_name_is_resolved_again_while_nginx_runs(self, upstream: str, target: str) -> None:
        block = _block(_directives(NGINX_CONF), f"upstream {upstream}")
        assert re.search(rf"server\s+{re.escape(target)}\s+resolve\s*;", block), (
            f"{target} is resolved once at start: a re-created container is a 502 until restart"
        )

    def test_it_has_the_shared_zone_that_resolve_requires(self, upstream: str, target: str) -> None:
        """Without a zone nginx refuses the ``resolve`` parameter outright."""
        block = _block(_directives(NGINX_CONF), f"upstream {upstream}")
        assert re.search(rf"zone\s+{upstream}\s+\S+\s*;", block)

    def test_connections_to_it_are_still_reused(self, upstream: str, target: str) -> None:
        block = _block(_directives(NGINX_CONF), f"upstream {upstream}")
        assert re.search(r"keepalive\s+\d+\s*;", block)


class TestResolver:
    def test_it_asks_dockers_dns(self) -> None:
        assert re.search(r"resolver\s+127\.0\.0\.11\b", _directives(NGINX_CONF))

    def test_it_does_not_keep_an_answer_for_dockers_ten_minute_ttl(self) -> None:
        """Docker answers with a 600-second TTL; honouring it is a 10-minute outage."""
        match = re.search(r"resolver\s+[^;]*\bvalid=(\d+)s", _directives(NGINX_CONF))
        assert match, "no valid= override, so the TTL Docker sends decides"
        assert int(match.group(1)) <= 30

    def test_the_image_is_new_enough_to_resolve_in_an_upstream(self) -> None:
        """Open-source nginx gained ``resolve`` in 1.27.3; older images fail to start."""
        match = re.fullmatch(r"nginx:(\d+)\.(\d+)(?:\.(\d+))?(-.+)?", _nginx_service()["image"])
        assert match, "the nginx image tag is no longer a readable version"
        major, minor, patch = int(match.group(1)), int(match.group(2)), match.group(3)
        assert (major, minor) >= (1, 27)
        if (major, minor) == (1, 27) and patch is not None:
            assert int(patch) >= 3


class TestWhoseAddressTheLimitsCount:
    def test_the_visitor_is_read_from_cloudflares_header(self) -> None:
        assert re.search(r"real_ip_header\s+CF-Connecting-IP\s*;", _directives(NGINX_CONF))

    def test_the_limits_are_keyed_on_the_resolved_address(self) -> None:
        text = _directives(NGINX_CONF)
        assert re.search(r"limit_req_zone\s+\$binary_remote_addr\s", text)
        assert re.search(r"limit_conn_zone\s+\$binary_remote_addr\s", text)

    def test_no_trusted_source_is_committed(self) -> None:
        """Who may name the visitor is a fact about one deployment.

        A literal ``set_real_ip_from`` here would be believed by every stack
        that runs this file, including one with no Cloudflare in front, where
        it would let a caller pick its own rate-limit bucket.
        """
        for path in (NGINX_CONF, SERVER_CONF):
            assert "set_real_ip_from" not in _directives(path), path.name

    def test_the_trusted_source_comes_only_from_the_deployment(self) -> None:
        trusted = re.findall(r"set_real_ip_from\s+([^;]+);", _directives(TEMPLATE))
        assert trusted == ["${NGINX_TUNNEL_SOURCE}"]

    def test_nginx_includes_what_the_template_renders(self) -> None:
        service = _nginx_service()
        output_dir = service["environment"]["NGINX_ENVSUBST_OUTPUT_DIR"]
        assert f"include {output_dir}/*.conf;" in _directives(NGINX_CONF)
        assert output_dir in service["tmpfs"], "conf.d is read-only: render elsewhere"
        assert "./nginx/templates:/etc/nginx/templates:ro" in service["volumes"]

    def test_nothing_is_trusted_until_the_deployment_says_so(self) -> None:
        """Local development has no tunnel, so no peer may name a visitor."""
        raw = COMPOSE.read_text(encoding="utf-8")
        assert "NGINX_TUNNEL_SOURCE: ${NGINX_TUNNEL_SOURCE:-127.0.0.1}" in raw

    def test_the_api_is_told_the_address_nginx_validated(self) -> None:
        """Not the caller's own copy of the header, which the API would believe."""
        api = _block(_directives(SERVER_CONF), "location /api/")
        assert re.search(r"proxy_set_header\s+CF-Connecting-IP\s+\$remote_addr\s*;", api)
