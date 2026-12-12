"""hubclient.mask: hide site values in text. Every value here is made up."""

import pytest

from hubclient.mask import Mask

pytestmark = pytest.mark.unit

# Built at run time, so no address is written in a file.
IP = ".".join(["10", "1", "2", "3"])
OTHER_IP = ".".join(["10", "9", "8", "7"])

URL = "https://hub.example.test:8443/prefixpath/user/ana.lima%40mail.example.test/"
NAME = "ana.lima@mail.example.test"
LOCAL = "ana.lima"
ESCAPED = "ana-2elima-40mail-2eexample-2etest"


def mask(line, url=URL):
    return Mask(url).apply(line)


def test_a_line_without_a_term_is_unchanged():
    line = "0:05 47% Spawning server for the pod, 100% sure, version 1.2.3"

    assert mask(line) == line


def test_an_empty_line():
    assert mask("") == ""


# --- the user name ---


def test_user_name_raw():
    assert mask(f"user {NAME} here") == "user *** here"


def test_user_name_percent_quoted():
    assert mask("path ana.lima%40mail.example.test here") == "path *** here"


def test_user_name_in_the_spawner_escape_form():
    assert mask(f"pod jupyter-{ESCAPED} pending") == "pod jupyter-*** pending"


def test_escape_form_is_lower_case_and_escapes_each_other_character():
    url = "https://hub.example.test/user/Ana-Lima/"

    assert mask("pod jupyter-ana-2dlima ok", url) == "pod jupyter-*** ok"
    assert mask("name Ana-Lima ok", url) == "name *** ok"


def test_local_part_of_the_user_name():
    assert mask(f"hello {LOCAL} bye") == "hello *** bye"


def test_a_short_local_part_is_not_a_term():
    url = "https://hub.example.test/user/al%40mail.example.test/"

    assert mask("al is a name, alone", url) == "al is a name, alone"
    assert mask("mail al@mail.example.test", url) == "mail ***"


def test_user_name_without_at_has_no_local_part():
    url = "https://hub.example.test/user/zeta/"

    assert mask("zeta and zeta-2dx", url) == "*** and ***-2dx"


def test_case_does_not_matter():
    assert mask("USER ANA.LIMA@MAIL.EXAMPLE.TEST here") == "USER *** here"
    assert mask("pod JUPYTER-ANA-2ELIMA-40MAIL-2EEXAMPLE-2ETEST x").count("***") == 1


# --- the hub host and the path prefix ---


def test_hub_host():
    assert mask("connect to hub.example.test now") == "connect to *** now"


def test_hub_host_keeps_the_port():
    assert mask("connect hub.example.test:8443 now") == "connect ***:8443 now"


def test_hub_host_in_a_url():
    assert mask("GET https://hub.example.test/hub/api") == "GET https://***/hub/api"


def test_host_case_does_not_matter():
    assert mask("see HUB.EXAMPLE.TEST ok") == "see *** ok"


def test_hub_host_that_is_an_address():
    url = f"https://{IP}:8443/user/zeta/"

    assert mask(f"connect {IP}:8443 now", url) == "connect ***:8443 now"


def test_path_prefix_without_its_slashes():
    assert mask("GET /prefixpath/hub/api/users") == "GET /***/hub/api/users"


def test_a_short_path_prefix_is_not_a_term():
    url = "https://hub.example.test/h/user/zeta/"

    assert mask("GET /h/hub/api", url) == "GET /h/hub/api"


def test_no_path_prefix():
    url = "https://hub.example.test/user/zeta/"

    assert mask("GET /hub/api/users", url) == "GET /hub/api/users"


# --- e-mails, addresses, host names, hex ---


def test_email():
    assert mask("contact someone@site.example.test now") == "contact *** now"


def test_email_with_a_percent_encoded_at():
    assert mask("contact someone%40site.example.test now") == "contact *** now"


def test_email_with_plus_and_dash():
    assert mask("to first.last+tag@a-b.example.org.") == "to ***."


def test_ipv4():
    assert mask(f"from {OTHER_IP} to {IP}:80 done") == "from *** to ***:80 done"


def test_host_name_with_two_dots_and_a_letter_tld():
    assert mask("node1.cluster.example.test is down") == "*** is down"


def test_one_dot_is_not_a_host_name():
    assert mask("see two.parts and file.txt") == "see two.parts and file.txt"


def test_digits_after_dots_are_not_a_host_name():
    assert mask("version 1.2.3 and 4.5.67") == "version 1.2.3 and 4.5.67"


HEX32 = "a1b2c3d4" * 4


def test_hex_run_of_32():
    assert mask(f"token={HEX32} end") == "token=*** end"


def test_hex_run_longer_than_32_and_upper_case():
    assert mask(f"id {HEX32.upper()}{HEX32} end") == "id *** end"


def test_hex_run_of_31_is_unchanged():
    assert mask(f"id {HEX32[:31]} end") == f"id {HEX32[:31]} end"


def test_several_terms_in_one_line():
    line = f"{NAME} at {IP} via hub.example.test hex {HEX32}"
    out = mask(line)

    assert out == "*** at *** via *** hex ***"


@pytest.mark.parametrize(
    "secret", [NAME, LOCAL, ESCAPED, "hub.example.test", "prefixpath", IP, HEX32]
)
def test_no_secret_is_left(secret):
    out = mask(f"a {secret.upper()} b {secret} c")

    assert secret.lower() not in out.lower()
    assert "***" in out


# --- the spawner's safe slug of the user name ---


def test_safe_slug_in_a_pod_name():
    line = "pod jupyter-ana-lima-mail-example-test---1a2b3c4d is pending"

    assert mask(line) == "pod jupyter-***---1a2b3c4d is pending"


def test_safe_slug_is_lower_case_with_runs_collapsed_and_ends_stripped():
    url = "https://hub.example.test/user/_Zed..Alpha__Beta-/"

    assert mask("pod jupyter-zed-alpha-beta---1a2b3c4d ok", url) == "pod jupyter-***---1a2b3c4d ok"


def test_a_short_safe_slug_is_not_a_term():
    url = "https://hub.example.test/user/Q./"

    assert mask("pod jupyter-q---1a2b3c4d ok", url) == "pod jupyter-q---1a2b3c4d ok"


def test_safe_slug_case_does_not_matter():
    assert mask("pod JUPYTER-ANA-LIMA-MAIL-EXAMPLE-TEST---1A2B3C4D").startswith("pod JUPYTER-***")
