"""Testes da lógica de idempotência, proteção Always Free e tratamento de erros.

Nenhum teste fala com a Oracle: a API é substituída por ``FakeGateway`` (lógica) ou
por um ``call_api`` interceptado (contrato com o SDK oficial).
"""

from __future__ import annotations

import dataclasses
from unittest import mock

import oci
import pytest

import arm_catcher as ac
from arm_catcher import InstanceInfo, Result, SubnetInfo

TENANCY = "ocid1.tenancy.oc1..aaaaaaaatenancy"
USER = "ocid1.user.oc1..aaaaaaaauser"
COMPARTMENT = "ocid1.compartment.oc1..aaaaaaaacompartment"
SUBNET = "ocid1.subnet.oc1.sa-saopaulo-1.aaaaaaaasubnet"
FINGERPRINT = ":".join(["ab"] * 16)
FAKE_PRIVATE_KEY = "-----BEGIN PRIVATE KEY-----\nTESTKEYCONTENTnotreal\n-----END PRIVATE KEY-----"
SSH_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyOnly user@host"
AD = "Abcd:SA-SAOPAULO-1-AD-1"


def base_env(**overrides):
    env = {
        "OCI_USER_OCID": USER,
        "OCI_TENANCY_OCID": TENANCY,
        "OCI_FINGERPRINT": FINGERPRINT,
        "OCI_PRIVATE_KEY": FAKE_PRIVATE_KEY,
        "OCI_REGION": "sa-saopaulo-1",
        "OCI_COMPARTMENT_OCID": COMPARTMENT,
        "OCI_SUBNET_OCID": SUBNET,
        "OCI_SSH_PUBLIC_KEY": SSH_KEY,
    }
    env.update(overrides)
    return {k: v for k, v in env.items() if v is not None}


def settings(**overrides):
    return dataclasses.replace(ac.load_settings(base_env()), **overrides)


def service_error(status, code, message):
    return oci.exceptions.ServiceError(status, code, {"opc-request-id": "req-123"}, message)


def capacity_error():
    return service_error(500, "InternalError", "Out of host capacity.")


def instance(name="oracle-docker-server", state="RUNNING", shape=ac.A1_SHAPE, ocpus=2.0,
             memory=12.0, iid="ocid1.instance.oc1.sa-saopaulo-1.aaaaaaaavm", tags=None,
             compartment=COMPARTMENT):
    return InstanceInfo(id=iid, display_name=name, lifecycle_state=state, shape=shape, ocpus=ocpus,
                        memory_gb=memory, compartment_id=compartment, freeform_tags=tags or {})


class FakeGateway:
    """Simula a OCI em memória. Instâncias lançadas passam a aparecer em list_instances."""

    def __init__(self, instances=None, storage_gb=0, home="sa-saopaulo-1", ads=(AD,),
                 subnet=None, launch_result=None, states_after_launch=("RUNNING",)):
        self.instances = list(instances or [])
        self.storage_gb = storage_gb
        self.home = home
        self.ads = list(ads)
        self.subnet = subnet or SubnetInfo(id=SUBNET, prohibit_public_ip=False, availability_domain=None)
        self.launch_result = launch_result
        self.states_after_launch = list(states_after_launch)
        self.launch_calls = []
        self.list_error = None

    def home_region(self):
        return self.home

    def availability_domains(self):
        return self.ads

    def compartments_to_scan(self, target):
        return [TENANCY, target]

    def list_instances(self, compartment_id):
        if self.list_error:
            raise self.list_error
        return [i for i in self.instances if i.compartment_id == compartment_id]

    def block_storage_gb(self, compartment_id, availability_domains):
        return self.storage_gb if compartment_id == COMPARTMENT else 0

    def get_subnet(self, subnet_id):
        return self.subnet

    def find_image(self, os_name, os_version, shape):
        assert shape == ac.A1_SHAPE
        return "ocid1.image.oc1.sa-saopaulo-1.aaaaaaaaimage", f"Canonical-Ubuntu-{os_version}-aarch64-2026.10.01-0"

    def validate_image(self, image_id, shape):
        return "custom-aarch64"

    def launch(self, request):
        self.launch_calls.append(request)
        if isinstance(self.launch_result, Exception):
            raise self.launch_result
        created = instance(name=request.display_name, state="PROVISIONING",
                           iid=f"ocid1.instance.oc1.sa-saopaulo-1.new{len(self.launch_calls)}",
                           compartment=request.compartment_id, tags={ac.MANAGED_TAG_KEY: ac.MANAGED_TAG_VALUE})
        self.instances.append(created)
        return created

    def get_instance(self, instance_id):
        inst = next(i for i in self.instances if i.id == instance_id)
        if self.states_after_launch:
            inst.lifecycle_state = self.states_after_launch.pop(0)
        return inst


class FakeClock:
    def __init__(self):
        self.t = 1_000_000.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def run(gw, **settings_overrides):
    clock = FakeClock()
    return ac.run(settings(**settings_overrides), gw, sleep=clock.sleep, now=clock.now)


def run_main(gw, tmp_path, monkeypatch, env=None):
    out = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(ac.time, "sleep", lambda s: None)
    code = ac.main(env or base_env(), gateway_factory=lambda s: gw)
    return code, out.read_text()


# ---------------------------------------------------------------------------
# Configuração
# ---------------------------------------------------------------------------


class TestSettings:
    def test_defaults_match_requested_vm(self):
        s = ac.load_settings(base_env())
        assert (s.ocpus, s.memory_gb, s.boot_volume_gb) == (2.0, 12.0, 50)
        assert s.display_name == "oracle-docker-server"
        assert s.image_os == "Canonical Ubuntu" and s.image_os_version == "24.04"
        assert s.dry_run is False

    def test_missing_secrets_are_listed(self):
        with pytest.raises(ac.CatcherError) as err:
            ac.load_settings(base_env(OCI_PRIVATE_KEY="", OCI_SUBNET_OCID=None))
        assert err.value.result is Result.CONFIG_ERROR
        assert "OCI_PRIVATE_KEY" in err.value.message and "OCI_SUBNET_OCID" in err.value.message

    def test_compartment_defaults_to_tenancy(self):
        s = ac.load_settings(base_env(OCI_COMPARTMENT_OCID=""))
        assert s.compartment_ocid == TENANCY

    def test_escaped_newlines_in_private_key(self):
        s = ac.load_settings(base_env(OCI_PRIVATE_KEY=FAKE_PRIVATE_KEY.replace("\n", "\\n")))
        assert s.private_key.count("\n") == 3

    def test_private_key_pasted_as_ssh_key_is_rejected(self):
        with pytest.raises(ac.CatcherError) as err:
            ac.load_settings(base_env(OCI_SSH_PUBLIC_KEY="-----BEGIN OPENSSH PRIVATE KEY----- abc"))
        assert "CHAVE PRIVADA" in err.value.message
        assert "abc" not in err.value.message

    @pytest.mark.parametrize("name,value", [
        ("INSTANCE_OCPUS", "4"),
        ("INSTANCE_MEMORY_GB", "24"),
        ("INSTANCE_BOOT_VOLUME_GB", "250"),
        ("INSTANCE_BOOT_VOLUME_GB", "20"),
        ("OCI_FINGERPRINT", "not-a-fingerprint"),
        ("OCI_SUBNET_OCID", "ocid1.vcn.oc1..wrongtype"),
        ("OCI_REGION", "Sao Paulo"),
    ])
    def test_invalid_values_rejected(self, name, value):
        with pytest.raises(ac.CatcherError) as err:
            ac.load_settings(base_env(**{name: value}))
        assert err.value.result is Result.CONFIG_ERROR

    def test_secrets_not_in_repr(self):
        text = repr(ac.load_settings(base_env()))
        assert "TESTKEYCONTENT" not in text and "AAAAC3" not in text

    def test_large_shape_requires_explicit_limit(self):
        with pytest.raises(ac.CatcherError) as err:
            ac.load_settings(base_env(INSTANCE_OCPUS="4", INSTANCE_MEMORY_GB="24"))
        assert "A1_OCPU_LIMIT" in err.value.message
        s = ac.load_settings(base_env(INSTANCE_OCPUS="4", INSTANCE_MEMORY_GB="24", INSTANCE_BOOT_VOLUME_GB="100",
                                      A1_OCPU_LIMIT="4", A1_MEMORY_LIMIT_GB="24"))
        assert (s.ocpus, s.memory_gb, s.boot_volume_gb) == (4.0, 24.0, 100)
        assert (s.a1_ocpu_limit, s.a1_memory_limit_gb) == (4.0, 24.0)

    @pytest.mark.parametrize("name,value", [("A1_OCPU_LIMIT", "8"), ("A1_MEMORY_LIMIT_GB", "48")])
    def test_limit_override_is_capped_at_old_free_tier(self, name, value):
        with pytest.raises(ac.CatcherError):
            ac.load_settings(base_env(**{name: value}))

    def test_workflow_env_is_valid(self):
        # Garante que os valores fixos do workflow passam na validação do script.
        import pathlib
        import re

        wf = pathlib.Path(__file__).parents[1] / ".github/workflows/oracle-arm-catcher.yml"
        pairs = re.findall(r'^ {10}([A-Z0-9_]+): "?([^"\n$]+?)"?$', wf.read_text(), re.M)
        env = {k: v for k, v in pairs if not k.startswith(("OCI_", "GH_")) or k == "OCI_REGION"}
        s = ac.load_settings(base_env(**env))
        assert (s.ocpus, s.memory_gb, s.boot_volume_gb) == (2.0, 12.0, 100)
        assert (s.a1_ocpu_limit, s.a1_memory_limit_gb) == (2.0, 12.0)
        assert s.region == "sa-saopaulo-1" and s.display_name == "oracle-docker-server"
        text = wf.read_text()
        # Sem cron do GitHub: o disparo vem só do cron-job.org (workflow_dispatch).
        assert re.search(r"^\s+schedule:", text, re.M) is None
        assert re.search(r"^\s+workflow_dispatch:", text, re.M)

    def test_retry_token_from_run(self):
        s = ac.load_settings(base_env(GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="2"))
        assert s.retry_token == "arm-catcher-42-2"


# ---------------------------------------------------------------------------
# Classificação de erros
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status,code,message,expected", [
    (500, "InternalError", "Out of host capacity.", Result.NO_CAPACITY),
    (400, "InvalidParameter", "Out of capacity for shape VM.Standard.A1.Flex", Result.NO_CAPACITY),
    (429, "TooManyRequests", "Too many requests", Result.RATE_LIMITED),
    (401, "NotAuthenticated", "The required information to complete authentication was not provided", Result.AUTH_ERROR),
    (400, "LimitExceeded", "standard-a1-core-count", Result.QUOTA_EXCEEDED),
    (400, "QuotaExceeded", "quota exceeded", Result.QUOTA_EXCEEDED),
    (404, "NotAuthorizedOrNotFound", "not found", Result.CONFIG_ERROR),
    (400, "InvalidParameter", "bad image", Result.CONFIG_ERROR),
    (409, "Conflict", "conflict", Result.CONFIG_ERROR),
    (409, "IncorrectState", "busy", Result.TRANSIENT),
    (502, "Http502", "<html>", Result.TRANSIENT),
    (503, "ServiceUnavailable", "later", Result.TRANSIENT),
])
def test_classify_service_error(status, code, message, expected):
    assert ac.classify_service_error(status, code, message) is expected


# ---------------------------------------------------------------------------
# Idempotência / prevenção de duplicatas
# ---------------------------------------------------------------------------


class TestDuplicatePrevention:
    def test_creates_when_absent_and_confirms_running(self):
        gw = FakeGateway()
        assert run(gw) is Result.CREATED
        assert len(gw.launch_calls) == 1
        req = gw.launch_calls[0]
        assert (req.ocpus, req.memory_gb, req.boot_volume_gb) == (2.0, 12.0, 50)
        assert req.availability_domain == AD and req.assign_public_ip is True

    def test_running_vm_is_not_recreated(self):
        gw = FakeGateway(instances=[instance(state="RUNNING")])
        assert run(gw) is Result.EXISTS
        assert gw.launch_calls == []

    @pytest.mark.parametrize("state", ["PROVISIONING", "STARTING"])
    def test_vm_being_provisioned_is_not_recreated(self, state):
        gw = FakeGateway(instances=[instance(state=state)])
        assert run(gw) is Result.PROVISIONING
        assert gw.launch_calls == []

    @pytest.mark.parametrize("state", ["STOPPED", "STOPPING", "CREATING_IMAGE", "MOVING"])
    def test_other_live_states_count_as_existing(self, state):
        gw = FakeGateway(instances=[instance(state=state)])
        assert run(gw) is Result.EXISTS
        assert gw.launch_calls == []

    def test_matches_by_tag_even_if_renamed(self):
        gw = FakeGateway(instances=[instance(name="renamed", tags={"managed-by": "oracle-arm-catcher"})])
        assert run(gw) is Result.EXISTS
        assert gw.launch_calls == []

    def test_matches_in_other_compartment(self):
        gw = FakeGateway(instances=[instance(compartment=TENANCY)])
        assert run(gw) is Result.EXISTS
        assert gw.launch_calls == []

    def test_terminated_vm_is_ignored(self):
        gw = FakeGateway(instances=[instance(state="TERMINATED", ocpus=2, memory=12)])
        assert run(gw) is Result.CREATED
        assert len(gw.launch_calls) == 1

    def test_slow_provisioning_then_next_run_does_not_duplicate(self):
        # 1ª execução: Oracle aceita, mas a VM não chega a RUNNING dentro da janela.
        gw = FakeGateway(states_after_launch=["PROVISIONING"] * 100)
        assert run(gw, running_wait_seconds=60) is Result.PROVISIONING
        assert len(gw.launch_calls) == 1
        # 2ª execução (próximo cron): enxerga a VM em PROVISIONING e não cria outra.
        assert run(gw) is Result.PROVISIONING
        # 3ª execução: VM chegou a RUNNING -> EXISTS (dispara a desativação do agendamento).
        gw.instances[0].lifecycle_state = "RUNNING"
        assert run(gw) is Result.EXISTS
        assert len(gw.launch_calls) == 1

    def test_lost_launch_response_is_caught_next_run(self):
        # A criação chegou à Oracle, mas a resposta se perdeu (erro de rede).
        gw = FakeGateway()
        real_launch = gw.launch

        def launch_then_drop(request):
            real_launch(request)
            raise oci.exceptions.RequestException("connection reset")

        gw.launch = launch_then_drop
        with pytest.raises(oci.exceptions.RequestException):
            run(gw)
        assert len(gw.launch_calls) == 1
        gw.launch = real_launch
        assert run(gw) is Result.PROVISIONING
        assert len(gw.launch_calls) == 1

    def test_dry_run_never_launches(self):
        gw = FakeGateway()
        assert run(gw, dry_run=True) is Result.DRY_RUN
        assert gw.launch_calls == []

    def test_launch_then_terminated_is_failure(self):
        gw = FakeGateway(states_after_launch=["TERMINATED"])
        with pytest.raises(ac.CatcherError) as err:
            run(gw)
        assert err.value.result is Result.LAUNCH_FAILED


# ---------------------------------------------------------------------------
# Proteção Always Free
# ---------------------------------------------------------------------------


class TestFreeTierGuard:
    def test_other_a1_instance_blocks_creation(self):
        gw = FakeGateway(instances=[instance(name="outra", ocpus=1, memory=6)])
        with pytest.raises(ac.CatcherError) as err:
            run(gw)
        assert err.value.result is Result.QUOTA_EXCEEDED
        assert gw.launch_calls == []

    def test_non_a1_instances_do_not_count(self):
        gw = FakeGateway(instances=[instance(name="micro", shape="VM.Standard.E2.1.Micro", ocpus=1, memory=1)])
        assert run(gw) is Result.CREATED

    def test_storage_limit(self):
        gw = FakeGateway(storage_gb=151)
        with pytest.raises(ac.CatcherError) as err:
            run(gw)
        assert err.value.result is Result.QUOTA_EXCEEDED
        assert gw.launch_calls == []

    def test_4_24_with_raised_limit(self):
        gw = FakeGateway(storage_gb=100)
        assert run(gw, ocpus=4.0, memory_gb=24.0, boot_volume_gb=100,
                   a1_ocpu_limit=4.0, a1_memory_limit_gb=24.0) is Result.CREATED
        assert (gw.launch_calls[0].ocpus, gw.launch_calls[0].memory_gb) == (4.0, 24.0)
        assert gw.launch_calls[0].boot_volume_gb == 100

    def test_4_24_blocked_by_existing_a1(self):
        gw = FakeGateway(instances=[instance(name="outra", ocpus=1, memory=6)])
        with pytest.raises(ac.CatcherError) as err:
            run(gw, ocpus=4.0, memory_gb=24.0, a1_ocpu_limit=4.0, a1_memory_limit_gb=24.0)
        assert err.value.result is Result.QUOTA_EXCEEDED
        assert gw.launch_calls == []

    def test_200gb_boot_needs_no_other_volumes(self):
        assert run(FakeGateway(storage_gb=0), boot_volume_gb=200) is Result.CREATED
        gw = FakeGateway(storage_gb=1)
        with pytest.raises(ac.CatcherError) as err:
            run(gw, boot_volume_gb=200)
        assert err.value.result is Result.QUOTA_EXCEEDED
        assert gw.launch_calls == []

    def test_100gb_boot_storage_limit(self):
        gw = FakeGateway(storage_gb=101)
        with pytest.raises(ac.CatcherError):
            run(gw, boot_volume_gb=100)
        assert gw.launch_calls == []

    def test_storage_at_limit_is_ok(self):
        assert run(FakeGateway(storage_gb=150)) is Result.CREATED

    def test_not_home_region(self):
        gw = FakeGateway(home="us-ashburn-1")
        with pytest.raises(ac.CatcherError) as err:
            run(gw)
        assert err.value.result is Result.CONFIG_ERROR
        assert gw.launch_calls == []

    def test_private_subnet_rejected(self):
        gw = FakeGateway(subnet=SubnetInfo(SUBNET, prohibit_public_ip=True, availability_domain=None))
        with pytest.raises(ac.CatcherError) as err:
            run(gw)
        assert err.value.result is Result.CONFIG_ERROR


class TestAvailabilityDomain:
    def test_ad_specific_subnet_wins(self):
        gw = FakeGateway(ads=["AD-1", "AD-2"], subnet=SubnetInfo(SUBNET, False, "AD-2"))
        run(gw)
        assert gw.launch_calls[0].availability_domain == "AD-2"

    def test_rotates_between_windows(self):
        s = settings()
        subnet = SubnetInfo(SUBNET, False, None)
        picks = {ac.pick_availability_domain(s, ["AD-1", "AD-2"], subnet, lambda t=t: t) for t in (0, 300)}
        assert picks == {"AD-1", "AD-2"}


# ---------------------------------------------------------------------------
# main(): exit codes, outputs do GitHub e ausência de segredos nos logs
# ---------------------------------------------------------------------------


class TestMain:
    @pytest.mark.parametrize("error,expected_code,expected_result", [
        (capacity_error(), 0, "no_capacity"),
        (service_error(429, "TooManyRequests", "slow down"), 0, "rate_limited"),
        (service_error(503, "ServiceUnavailable", "x"), 0, "transient_error"),
        (oci.exceptions.RequestException("timeout"), 0, "transient_error"),
        (service_error(401, "NotAuthenticated", "bad signature"), 10, "auth_error"),
        (service_error(400, "LimitExceeded", "standard-a1-core-count"), 11, "quota_exceeded"),
        (service_error(404, "NotAuthorizedOrNotFound", "nope"), 12, "config_error"),
    ])
    def test_launch_errors(self, error, expected_code, expected_result, tmp_path, monkeypatch):
        gw = FakeGateway(launch_result=error)
        code, out = run_main(gw, tmp_path, monkeypatch)
        assert code == expected_code
        assert f"result={expected_result}" in out
        assert "done=false" in out
        assert len(gw.launch_calls) == 1  # exatamente uma tentativa por execução

    def test_no_capacity_message(self, tmp_path, monkeypatch, capsys):
        run_main(FakeGateway(launch_result=capacity_error()), tmp_path, monkeypatch)
        assert "Out of host capacity" in capsys.readouterr().out

    def test_auth_error_while_listing(self, tmp_path, monkeypatch):
        gw = FakeGateway()
        gw.list_error = service_error(401, "NotAuthenticated", "bad")
        code, out = run_main(gw, tmp_path, monkeypatch)
        assert code == 10 and "result=auth_error" in out
        assert gw.launch_calls == []

    def test_success_marks_done(self, tmp_path, monkeypatch):
        code, out = run_main(FakeGateway(), tmp_path, monkeypatch)
        assert code == 0 and "result=created" in out and "done=true" in out

    def test_existing_marks_done(self, tmp_path, monkeypatch):
        code, out = run_main(FakeGateway(instances=[instance()]), tmp_path, monkeypatch)
        assert code == 0 and "result=exists" in out and "done=true" in out

    def test_created_exports_instance_for_notification(self, tmp_path, monkeypatch):
        code, out = run_main(FakeGateway(), tmp_path, monkeypatch)
        assert code == 0
        assert "instance_id=ocid1.instance.oc1.sa-saopaulo-1.new1" in out
        assert "instance_state=RUNNING" in out

    def test_existing_exports_instance_for_notification(self, tmp_path, monkeypatch):
        _, out = run_main(FakeGateway(instances=[instance()]), tmp_path, monkeypatch)
        assert "instance_id=ocid1.instance.oc1.sa-saopaulo-1.aaaaaaaavm" in out
        assert "instance_state=RUNNING" in out

    def test_no_capacity_exports_no_instance(self, tmp_path, monkeypatch):
        _, out = run_main(FakeGateway(launch_result=capacity_error()), tmp_path, monkeypatch)
        assert "instance_id=\n" in out and "instance_state=\n" in out

    def test_unsafe_output_value_is_dropped(self, tmp_path, monkeypatch):
        out = tmp_path / "o.txt"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out))
        ac.write_outputs(Result.CREATED, {"instance_id": "x\ninjected=1", "instance_state": "RUNNING"})
        text = out.read_text()
        assert "injected" not in text and "instance_state=RUNNING" in text

    def test_provisioning_keeps_schedule(self, tmp_path, monkeypatch):
        code, out = run_main(FakeGateway(instances=[instance(state="PROVISIONING")]), tmp_path, monkeypatch)
        assert code == 0 and "result=provisioning" in out and "done=false" in out

    def test_config_error_without_gateway_call(self, tmp_path, monkeypatch):
        code, out = run_main(None, tmp_path, monkeypatch, env=base_env(OCI_TENANCY_OCID=""))
        assert code == 12 and "result=config_error" in out

    def test_secrets_never_logged(self, tmp_path, monkeypatch, capsys):
        for gw in (FakeGateway(), FakeGateway(launch_result=capacity_error()),
                   FakeGateway(launch_result=service_error(401, "NotAuthenticated", "x"))):
            run_main(gw, tmp_path, monkeypatch)
        logged = capsys.readouterr().out
        for secret in ("TESTKEYCONTENT", "AAAAC3NzaC1lZDI1NTE5", FINGERPRINT, USER):
            assert secret not in logged

    def test_annotations_escape_workflow_commands(self, monkeypatch, capsys):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        ac.log("linha1\n::add-mask::x 100%", "error")
        out = capsys.readouterr().out
        assert out.count("\n") == 1 and "%0A::add-mask::x 100%25" in out


# ---------------------------------------------------------------------------
# Contrato com o SDK oficial: parâmetros aceitos pelos métodos reais do `oci`
# ---------------------------------------------------------------------------


@pytest.fixture
def real_gateway(monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    s = ac.load_settings(base_env(OCI_PRIVATE_KEY=pem, GITHUB_RUN_ID="7"))
    gw = ac.OciGateway(s)
    calls = []
    models = oci.core.models

    def fake_call_api(self, resource_path, method, **kwargs):
        calls.append({"path": resource_path, "method": method, **kwargs})
        op = kwargs.get("operation_name")
        data = {
            "list_instances": [],
            "list_boot_volumes": [models.BootVolume(size_in_gbs=50, lifecycle_state="AVAILABLE")],
            "list_volumes": [],
            "list_images": [
                models.Image(id="ocid1.image.oc1..min", display_name="Canonical-Ubuntu-24.04-Minimal-aarch64-x"),
                models.Image(id="ocid1.image.oc1..full", display_name="Canonical-Ubuntu-24.04-aarch64-2026.10.01-0"),
            ],
            "get_subnet": models.Subnet(id=SUBNET, prohibit_public_ip_on_vnic=False, availability_domain=None),
            "launch_instance": models.Instance(id="ocid1.instance.oc1..new", display_name="oracle-docker-server",
                                              lifecycle_state="PROVISIONING", shape=ac.A1_SHAPE,
                                              compartment_id=COMPARTMENT),
            "list_compartments": [],
            "list_availability_domains": [oci.identity.models.AvailabilityDomain(name=AD)],
            "list_region_subscriptions": [oci.identity.models.RegionSubscription(
                region_name="sa-saopaulo-1", is_home_region=True)],
        }.get(op)
        return oci.response.Response(200, {}, data, None)

    monkeypatch.setattr(oci.base_client.BaseClient, "call_api", fake_call_api)
    return gw, s, calls


def test_sdk_contract(real_gateway):
    gw, s, calls = real_gateway
    assert gw.home_region() == "sa-saopaulo-1"
    assert gw.availability_domains() == [AD]
    assert gw.compartments_to_scan(COMPARTMENT) == [TENANCY, COMPARTMENT]
    assert gw.list_instances(COMPARTMENT) == []
    assert gw.block_storage_gb(COMPARTMENT, [AD]) == 50
    assert gw.get_subnet(SUBNET).prohibit_public_ip is False
    image_id, name = gw.find_image("Canonical Ubuntu", "24.04", ac.A1_SHAPE)
    assert image_id == "ocid1.image.oc1..full" and "aarch64" in name

    req = ac.LaunchRequest(COMPARTMENT, AD, SUBNET, image_id, "oracle-docker-server", 2.0, 12.0, 50,
                           SSH_KEY, True, s.retry_token)
    result = gw.launch(req)
    assert result.id == "ocid1.instance.oc1..new"

    launch = next(c for c in calls if c.get("operation_name") == "launch_instance")
    assert launch["header_params"]["opc-retry-token"] == "arm-catcher-7-1"
    body = launch["body"]
    assert body.shape == ac.A1_SHAPE
    assert (body.shape_config.ocpus, body.shape_config.memory_in_gbs) == (2.0, 12.0)
    assert body.source_details.boot_volume_size_in_gbs == 50
    assert body.metadata == {"ssh_authorized_keys": SSH_KEY}
    assert body.freeform_tags == {"managed-by": "oracle-arm-catcher"}
    assert body.create_vnic_details.assign_public_ip is True

    images = next(c for c in calls if c.get("operation_name") == "list_images")
    assert images["query_params"]["shape"] == ac.A1_SHAPE
    assert images["query_params"]["operatingSystemVersion"] == "24.04"
    assert images["query_params"]["compartmentId"] == COMPARTMENT


def test_launch_does_not_auto_retry(real_gateway):
    gw, s, _ = real_gateway
    seen = {}
    with mock.patch.object(gw._compute.base_client, "get_preferred_retry_strategy",
                           side_effect=lambda operation_retry_strategy, client_retry_strategy:
                           seen.setdefault("strategy", operation_retry_strategy)):
        req = ac.LaunchRequest(COMPARTMENT, AD, SUBNET, "ocid1.image.oc1..x", "n", 2.0, 12.0, 50,
                               SSH_KEY, True, None)
        gw.launch(req)
    assert isinstance(seen["strategy"], oci.retry.NoneRetryStrategy)
