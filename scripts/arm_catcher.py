#!/usr/bin/env python3
"""Uma tentativa de criar a VM Always Free Ampere A1 na Oracle Cloud.

Pensado para rodar no GitHub Actions a cada poucos minutos. Cada execução:

1. Lê e valida a configuração (variáveis de ambiente / GitHub Secrets).
2. Verifica se a VM alvo já existe (por nome ou tag). Se existir, não cria outra.
3. Verifica se a criação cabe nos limites Always Free (A1 e armazenamento).
4. Faz UMA chamada LaunchInstance.
5. Se a Oracle aceitar, aguarda o estado RUNNING por um tempo limitado.

Nenhuma credencial é gravada em disco ou impressa: a chave privada é passada ao SDK
em memória (``key_content``) e os erros são registrados apenas com status, código,
mensagem e ``opc-request-id``.

Exit codes:
    0  sucesso, VM já existente, em provisionamento, sem capacidade, rate limit
       ou erro transitório (aguarda o próximo agendamento)
    10 erro de autenticação
    11 cota / limite excedido (inclusive a proteção Always Free deste script)
    12 configuração inválida
    13 a Oracle aceitou a criação, mas a instância falhou (TERMINATED)

O resultado também é exportado em ``$GITHUB_OUTPUT`` como ``result=<valor>``.
"""

from __future__ import annotations

import dataclasses
import enum
import os
import re
import sys
import time
from typing import Callable, Iterable, Optional, Protocol

# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------

A1_SHAPE = "VM.Standard.A1.Flex"

# Limites Always Free documentados pela Oracle (Always Free Resources):
# A1: 1.500 OCPU-hora + 9.000 GB-hora/mês, equivalente a 2 OCPUs e 12 GB.
# Armazenamento em bloco: 200 GB somando boot volumes e block volumes.
#
# O limite A1 usado pela proteção é configurável (A1_OCPU_LIMIT / A1_MEMORY_LIMIT_GB) porque
# contas Pay As You Go reportadamente mantiveram o antigo 4 OCPU / 24 GB sem cobrança (não
# confirmado pela Oracle). O padrão é o limite oficial; o teto é o limite antigo.
DEFAULT_A1_OCPU_LIMIT = 2.0
DEFAULT_A1_MEMORY_LIMIT_GB = 12.0
MAX_A1_OCPU_LIMIT = 4.0
MAX_A1_MEMORY_LIMIT_GB = 24.0
FREE_BLOCK_STORAGE_GB = 200
MIN_BOOT_VOLUME_GB = 50  # padrão da Oracle; não reduzimos abaixo disso

MANAGED_TAG_KEY = "managed-by"
MANAGED_TAG_VALUE = "oracle-arm-catcher"

# Estados em que a instância ainda "existe" (ocupa cota / não deve ser duplicada).
TERMINAL_STATES = {"TERMINATING", "TERMINATED"}
IN_PROGRESS_STATES = {"PROVISIONING", "STARTING"}
VOLUME_GONE_STATES = {"TERMINATING", "TERMINATED"}

OCID_RE = re.compile(r"^ocid1\.[a-z0-9_]+\.[a-z0-9-]*\.[a-z0-9-]*\.[a-z0-9._-]+$")
FINGERPRINT_RE = re.compile(r"^([0-9a-f]{2}:){15}[0-9a-f]{2}$")
SSH_PUBLIC_KEY_RE = re.compile(
    r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com"
    r"|sk-ecdsa-sha2-nistp256@openssh\.com) [A-Za-z0-9+/=]+( [^\r\n]*)?$"
)
REGION_RE = re.compile(r"^[a-z]+-[a-z]+-\d+$")


class Result(str, enum.Enum):
    """Resultado de uma execução (exportado em $GITHUB_OUTPUT)."""

    CREATED = "created"  # criada e confirmada em RUNNING
    EXISTS = "exists"  # a VM alvo já existe (RUNNING, STOPPED...)
    PROVISIONING = "provisioning"  # existe, mas ainda não está RUNNING
    NO_CAPACITY = "no_capacity"  # Out of host capacity
    RATE_LIMITED = "rate_limited"  # HTTP 429
    TRANSIENT = "transient_error"  # 5xx / rede / 409 IncorrectState
    DRY_RUN = "dry_run"  # validação concluída, nada foi criado
    AUTH_ERROR = "auth_error"
    QUOTA_EXCEEDED = "quota_exceeded"
    CONFIG_ERROR = "config_error"
    LAUNCH_FAILED = "launch_failed"


EXIT_CODES = {
    Result.CREATED: 0,
    Result.EXISTS: 0,
    Result.PROVISIONING: 0,
    Result.NO_CAPACITY: 0,
    Result.RATE_LIMITED: 0,
    Result.TRANSIENT: 0,
    Result.DRY_RUN: 0,
    Result.AUTH_ERROR: 10,
    Result.QUOTA_EXCEEDED: 11,
    Result.CONFIG_ERROR: 12,
    Result.LAUNCH_FAILED: 13,
}

# Resultados que significam "a VM existe; o agendamento pode ser desligado".
DONE_RESULTS = {Result.CREATED, Result.EXISTS}


class CatcherError(Exception):
    """Erro com resultado já classificado."""

    def __init__(self, result: Result, message: str):
        super().__init__(message)
        self.result = result
        self.message = message


# ---------------------------------------------------------------------------
# Logs (formato de anotações do GitHub Actions)
# ---------------------------------------------------------------------------


def _escape_annotation(text: str) -> str:
    # Evita que mensagens vindas da API injetem comandos de workflow.
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def log(message: str, level: str = "info") -> None:
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"
    if in_actions and level in ("notice", "warning", "error"):
        print(f"::{level}::{_escape_annotation(message)}", flush=True)
    else:
        prefix = {"info": "", "notice": "NOTICE: ", "warning": "WARNING: ", "error": "ERROR: "}
        print(f"{prefix.get(level, '')}{message}", flush=True)


# ---------------------------------------------------------------------------
# Configuração
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Settings:
    user_ocid: str
    tenancy_ocid: str
    fingerprint: str
    private_key: str = dataclasses.field(repr=False)
    private_key_passphrase: Optional[str] = dataclasses.field(repr=False, default=None)
    region: str = "sa-saopaulo-1"
    compartment_ocid: str = ""
    subnet_ocid: str = ""
    ssh_public_key: str = dataclasses.field(repr=False, default="")
    image_ocid: Optional[str] = None
    availability_domain: Optional[str] = None
    display_name: str = "oracle-docker-server"
    ocpus: float = 2.0
    memory_gb: float = 12.0
    boot_volume_gb: int = 50
    image_os: str = "Canonical Ubuntu"
    image_os_version: str = "24.04"
    assign_public_ip: bool = True
    dry_run: bool = False
    running_wait_seconds: int = 480
    retry_token: Optional[str] = None
    a1_ocpu_limit: float = DEFAULT_A1_OCPU_LIMIT
    a1_memory_limit_gb: float = DEFAULT_A1_MEMORY_LIMIT_GB


def _env(environ: dict, name: str) -> Optional[str]:
    value = environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _parse_bool(value: Optional[str], default: bool, name: str) -> bool:
    if value is None:
        return default
    lowered = value.lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise CatcherError(Result.CONFIG_ERROR, f"{name} deve ser true/false (recebido: {value!r}).")


def _parse_number(value: Optional[str], default, cast, name: str):
    if value is None:
        return default
    try:
        return cast(value)
    except ValueError:
        raise CatcherError(Result.CONFIG_ERROR, f"{name} deve ser numérico.") from None


def normalize_private_key(raw: str) -> str:
    """Aceita a chave PEM com quebras reais ou com '\\n' literais."""
    key = raw.strip()
    if "\\n" in key and "\n" not in key:
        key = key.replace("\\n", "\n")
    return key + "\n"


def load_settings(environ: Optional[dict] = None) -> Settings:
    env = dict(os.environ if environ is None else environ)
    missing = [
        name
        for name in (
            "OCI_USER_OCID",
            "OCI_TENANCY_OCID",
            "OCI_FINGERPRINT",
            "OCI_PRIVATE_KEY",
            "OCI_REGION",
            "OCI_SUBNET_OCID",
            "OCI_SSH_PUBLIC_KEY",
        )
        if _env(env, name) is None
    ]
    if missing:
        raise CatcherError(
            Result.CONFIG_ERROR,
            "Variáveis obrigatórias ausentes (configure os GitHub Secrets): " + ", ".join(missing),
        )

    errors = []
    user = _env(env, "OCI_USER_OCID")
    tenancy = _env(env, "OCI_TENANCY_OCID")
    compartment = _env(env, "OCI_COMPARTMENT_OCID") or tenancy
    subnet = _env(env, "OCI_SUBNET_OCID")
    image = _env(env, "OCI_IMAGE_OCID")
    for name, value, kind in (
        ("OCI_USER_OCID", user, "user"),
        ("OCI_TENANCY_OCID", tenancy, "tenancy"),
        ("OCI_COMPARTMENT_OCID", compartment, None),
        ("OCI_SUBNET_OCID", subnet, "subnet"),
        ("OCI_IMAGE_OCID", image, "image"),
    ):
        if value is None:
            continue
        if not OCID_RE.match(value) or (kind and not value.startswith(f"ocid1.{kind}.")):
            errors.append(f"{name} não parece um OCID válido" + (f" do tipo '{kind}'" if kind else ""))
    if compartment and not (
        compartment.startswith("ocid1.compartment.") or compartment.startswith("ocid1.tenancy.")
    ):
        errors.append("OCI_COMPARTMENT_OCID deve ser um OCID de compartment ou da tenancy")

    fingerprint = _env(env, "OCI_FINGERPRINT").lower()
    if not FINGERPRINT_RE.match(fingerprint):
        errors.append("OCI_FINGERPRINT deve ter o formato aa:bb:...:ff (16 pares hexadecimais)")

    region = _env(env, "OCI_REGION")
    if not REGION_RE.match(region):
        errors.append("OCI_REGION inválida (ex.: sa-saopaulo-1)")

    private_key = normalize_private_key(env["OCI_PRIVATE_KEY"])
    if "PRIVATE KEY-----" not in private_key or "-----BEGIN" not in private_key:
        errors.append("OCI_PRIVATE_KEY deve conter a chave privada PEM completa (BEGIN/END PRIVATE KEY)")

    ssh_key = _env(env, "OCI_SSH_PUBLIC_KEY")
    if "PRIVATE KEY" in ssh_key:
        errors.append(
            "OCI_SSH_PUBLIC_KEY contém uma CHAVE PRIVADA. Use apenas o conteúdo do arquivo .pub "
            "e considere a chave privada comprometida."
        )
    elif not SSH_PUBLIC_KEY_RE.match(ssh_key):
        errors.append("OCI_SSH_PUBLIC_KEY deve ser uma linha de chave pública OpenSSH (ex.: 'ssh-ed25519 AAAA...')")

    ocpus = _parse_number(_env(env, "INSTANCE_OCPUS"), 2.0, float, "INSTANCE_OCPUS")
    memory = _parse_number(_env(env, "INSTANCE_MEMORY_GB"), 12.0, float, "INSTANCE_MEMORY_GB")
    boot = _parse_number(_env(env, "INSTANCE_BOOT_VOLUME_GB"), 50, int, "INSTANCE_BOOT_VOLUME_GB")
    wait = _parse_number(_env(env, "RUNNING_WAIT_SECONDS"), 480, int, "RUNNING_WAIT_SECONDS")
    ocpu_limit = _parse_number(_env(env, "A1_OCPU_LIMIT"), DEFAULT_A1_OCPU_LIMIT, float, "A1_OCPU_LIMIT")
    memory_limit = _parse_number(
        _env(env, "A1_MEMORY_LIMIT_GB"), DEFAULT_A1_MEMORY_LIMIT_GB, float, "A1_MEMORY_LIMIT_GB"
    )
    if not 1 <= ocpu_limit <= MAX_A1_OCPU_LIMIT:
        errors.append(f"A1_OCPU_LIMIT deve estar entre 1 e {MAX_A1_OCPU_LIMIT:g}")
    if not 1 <= memory_limit <= MAX_A1_MEMORY_LIMIT_GB:
        errors.append(f"A1_MEMORY_LIMIT_GB deve estar entre 1 e {MAX_A1_MEMORY_LIMIT_GB:g}")
    if not 1 <= ocpus <= ocpu_limit:
        errors.append(f"INSTANCE_OCPUS deve estar entre 1 e A1_OCPU_LIMIT ({ocpu_limit:g})")
    if not 1 <= memory <= memory_limit:
        errors.append(f"INSTANCE_MEMORY_GB deve estar entre 1 e A1_MEMORY_LIMIT_GB ({memory_limit:g})")
    if not MIN_BOOT_VOLUME_GB <= boot <= FREE_BLOCK_STORAGE_GB:
        errors.append(
            f"INSTANCE_BOOT_VOLUME_GB deve estar entre {MIN_BOOT_VOLUME_GB} e {FREE_BLOCK_STORAGE_GB}"
        )
    if not 0 <= wait <= 1800:
        errors.append("RUNNING_WAIT_SECONDS deve estar entre 0 e 1800")

    display_name = _env(env, "INSTANCE_DISPLAY_NAME") or "oracle-docker-server"
    if not re.match(r"^[A-Za-z0-9._-]{1,64}$", display_name):
        errors.append("INSTANCE_DISPLAY_NAME deve ter até 64 caracteres [A-Za-z0-9._-]")

    if errors:
        raise CatcherError(Result.CONFIG_ERROR, "Configuração inválida:\n- " + "\n- ".join(errors))

    run_id = _env(env, "GITHUB_RUN_ID")
    run_attempt = _env(env, "GITHUB_RUN_ATTEMPT") or "1"
    retry_token = f"arm-catcher-{run_id}-{run_attempt}" if run_id else None

    return Settings(
        user_ocid=user,
        tenancy_ocid=tenancy,
        fingerprint=fingerprint,
        private_key=private_key,
        private_key_passphrase=_env(env, "OCI_PRIVATE_KEY_PASSPHRASE"),
        region=region,
        compartment_ocid=compartment,
        subnet_ocid=subnet,
        ssh_public_key=ssh_key,
        image_ocid=image,
        availability_domain=_env(env, "OCI_AVAILABILITY_DOMAIN"),
        display_name=display_name,
        ocpus=ocpus,
        memory_gb=memory,
        boot_volume_gb=boot,
        image_os=_env(env, "IMAGE_OS") or "Canonical Ubuntu",
        image_os_version=_env(env, "IMAGE_OS_VERSION") or "24.04",
        assign_public_ip=_parse_bool(_env(env, "ASSIGN_PUBLIC_IP"), True, "ASSIGN_PUBLIC_IP"),
        dry_run=_parse_bool(_env(env, "DRY_RUN"), False, "DRY_RUN"),
        running_wait_seconds=wait,
        retry_token=retry_token,
        a1_ocpu_limit=ocpu_limit,
        a1_memory_limit_gb=memory_limit,
    )


# ---------------------------------------------------------------------------
# Modelos simples (independentes do SDK, facilitam testes)
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class InstanceInfo:
    id: str
    display_name: str
    lifecycle_state: str
    shape: str
    ocpus: float = 0.0
    memory_gb: float = 0.0
    compartment_id: str = ""
    freeform_tags: dict = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class SubnetInfo:
    id: str
    prohibit_public_ip: bool
    availability_domain: Optional[str]


@dataclasses.dataclass
class LaunchRequest:
    compartment_id: str
    availability_domain: str
    subnet_id: str
    image_id: str
    display_name: str
    ocpus: float
    memory_gb: float
    boot_volume_gb: int
    ssh_public_key: str = dataclasses.field(repr=False)
    assign_public_ip: bool
    retry_token: Optional[str]


class Gateway(Protocol):
    """Operações OCI usadas pelo catcher. Implementada por ``OciGateway`` e por fakes nos testes."""

    def home_region(self) -> Optional[str]: ...
    def availability_domains(self) -> list[str]: ...
    def compartments_to_scan(self, target: str) -> list[str]: ...
    def list_instances(self, compartment_id: str) -> list[InstanceInfo]: ...
    def block_storage_gb(self, compartment_id: str, availability_domains: list[str]) -> int: ...
    def get_subnet(self, subnet_id: str) -> SubnetInfo: ...
    def find_image(self, os_name: str, os_version: str, shape: str) -> tuple[str, str]: ...
    def validate_image(self, image_id: str, shape: str) -> str: ...
    def launch(self, request: LaunchRequest) -> InstanceInfo: ...
    def get_instance(self, instance_id: str) -> InstanceInfo: ...


# ---------------------------------------------------------------------------
# Classificação de erros
# ---------------------------------------------------------------------------


def classify_service_error(status: int, code: str, message: str) -> Result:
    text = (message or "").lower()
    if "out of host capacity" in text or "out of capacity" in text:
        return Result.NO_CAPACITY
    if status == 429:
        return Result.RATE_LIMITED
    if status == 401:
        return Result.AUTH_ERROR
    if code in ("LimitExceeded", "QuotaExceeded"):
        return Result.QUOTA_EXCEEDED
    if status == 409 and code in ("IncorrectState", "LockConflict"):
        return Result.TRANSIENT
    if status >= 500:
        return Result.TRANSIENT
    return Result.CONFIG_ERROR


_HINTS = {
    Result.AUTH_ERROR: (
        "Autenticação recusada. Confira OCI_USER_OCID, OCI_TENANCY_OCID, OCI_FINGERPRINT e "
        "OCI_PRIVATE_KEY (a chave pública correspondente precisa estar em 'API keys' do usuário) "
        "e se OCI_REGION é uma região assinada pela tenancy."
    ),
    Result.QUOTA_EXCEEDED: (
        "Limite/cota excedido. Verifique se já existem instâncias A1 ou volumes ocupando a cota "
        "configurada (A1_OCPU_LIMIT / A1_MEMORY_LIMIT_GB / 200 GB). Se a conta não for Pay As You "
        "Go, o limite real de A1 é 2 OCPUs / 12 GB. Nada foi criado."
    ),
    Result.CONFIG_ERROR: (
        "Requisição rejeitada. Confira se compartment, subnet e imagem existem na mesma região "
        "e se o usuário tem as políticas IAM documentadas no README."
    ),
}


def describe_exception(exc: BaseException) -> tuple[Result, str]:
    """Converte exceções do SDK/rede em (Result, mensagem segura para log)."""
    import oci  # importação tardia: os testes de lógica pura não precisam do SDK

    if isinstance(exc, CatcherError):
        return exc.result, exc.message
    if isinstance(exc, oci.exceptions.ServiceError):
        result = classify_service_error(exc.status, exc.code or "", exc.message or "")
        text = f"OCI {exc.status} {exc.code}: {exc.message} (opc-request-id: {exc.request_id})"
        hint = _HINTS.get(result)
        return result, f"{text}\n{hint}" if hint else text
    if isinstance(exc, (oci.exceptions.InvalidConfig, oci.exceptions.InvalidPrivateKey,
                        oci.exceptions.MissingPrivateKeyPassphrase)):
        # Não incluímos o conteúdo da exceção além do tipo/campos para não vazar dados.
        detail = exc.args[0] if isinstance(exc, oci.exceptions.InvalidConfig) and exc.args else ""
        return Result.CONFIG_ERROR, f"Credenciais OCI inválidas ({type(exc).__name__}) {detail}".strip()
    if isinstance(exc, (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout,
                        oci.exceptions.BaseRequestException, ConnectionError, TimeoutError)):
        return Result.TRANSIENT, f"Erro de rede ao falar com a OCI ({type(exc).__name__})."
    raise exc


# ---------------------------------------------------------------------------
# Lógica principal
# ---------------------------------------------------------------------------


def is_target(instance: InstanceInfo, settings: Settings) -> bool:
    return (
        instance.display_name == settings.display_name
        or instance.freeform_tags.get(MANAGED_TAG_KEY) == MANAGED_TAG_VALUE
    )


def find_existing_target(instances: Iterable[InstanceInfo], settings: Settings) -> Optional[InstanceInfo]:
    alive = [i for i in instances if i.lifecycle_state not in TERMINAL_STATES and is_target(i, settings)]
    if not alive:
        return None
    # Prioriza a instância mais "avançada" para o relatório.
    order = {"RUNNING": 0, "STARTING": 1, "PROVISIONING": 2}
    return sorted(alive, key=lambda i: order.get(i.lifecycle_state, 3))[0]


def check_free_tier(instances: Iterable[InstanceInfo], storage_gb: int, settings: Settings) -> None:
    a1 = [i for i in instances if i.shape == A1_SHAPE and i.lifecycle_state not in TERMINAL_STATES]
    used_ocpus = sum(i.ocpus for i in a1)
    used_memory = sum(i.memory_gb for i in a1)
    if (used_ocpus + settings.ocpus > settings.a1_ocpu_limit
            or used_memory + settings.memory_gb > settings.a1_memory_limit_gb):
        raise CatcherError(
            Result.QUOTA_EXCEEDED,
            f"Já existem {len(a1)} instância(s) A1 usando {used_ocpus:g} OCPU / {used_memory:g} GB. "
            f"Criar mais {settings.ocpus:g} OCPU / {settings.memory_gb:g} GB passaria do Always Free "
            f"configurado ({settings.a1_ocpu_limit:g} OCPU / {settings.a1_memory_limit_gb:g} GB). "
            "Nada foi criado.",
        )
    if storage_gb + settings.boot_volume_gb > FREE_BLOCK_STORAGE_GB:
        raise CatcherError(
            Result.QUOTA_EXCEEDED,
            f"Volumes existentes somam {storage_gb} GB. Um boot volume de {settings.boot_volume_gb} GB "
            f"passaria dos {FREE_BLOCK_STORAGE_GB} GB Always Free. Nada foi criado.",
        )


def pick_availability_domain(settings: Settings, ads: list[str], subnet: SubnetInfo,
                             now: Callable[[], float]) -> str:
    if subnet.availability_domain:
        if settings.availability_domain and settings.availability_domain != subnet.availability_domain:
            raise CatcherError(
                Result.CONFIG_ERROR,
                "OCI_AVAILABILITY_DOMAIN difere do AD da subnet (subnet específica de AD).",
            )
        return subnet.availability_domain
    if settings.availability_domain:
        if settings.availability_domain not in ads:
            raise CatcherError(Result.CONFIG_ERROR, "OCI_AVAILABILITY_DOMAIN não existe nesta região.")
        return settings.availability_domain
    if not ads:
        raise CatcherError(Result.CONFIG_ERROR, "Nenhum availability domain encontrado na região.")
    # Uma tentativa por execução; em regiões com vários ADs, alterna a cada janela de 5 min.
    return sorted(ads)[int(now() // 300) % len(ads)]


def report_existing(instance: InstanceInfo) -> Result:
    if instance.lifecycle_state == "RUNNING":
        log(f"VM já existe e está RUNNING: {instance.id}. Nenhuma criação será feita.", "notice")
        return Result.EXISTS
    if instance.lifecycle_state in IN_PROGRESS_STATES:
        log(
            f"VM já criada e em {instance.lifecycle_state}: {instance.id}. "
            "Não será iniciada uma segunda criação; a próxima execução confirma o estado.",
            "notice",
        )
        return Result.PROVISIONING
    log(
        f"VM já existe no estado {instance.lifecycle_state}: {instance.id}. Nenhuma criação será feita.",
        "notice",
    )
    return Result.EXISTS


def wait_for_running(gateway: Gateway, instance: InstanceInfo, timeout: int,
                     sleep: Callable[[float], None], now: Callable[[], float],
                     poll_interval: float = 15.0, report: Optional[dict] = None) -> Result:
    deadline = now() + timeout
    current = instance
    while True:
        _record(report, current)
        state = current.lifecycle_state
        if state == "RUNNING":
            log(f"VM criada e RUNNING: {current.id}", "notice")
            return Result.CREATED
        if state in TERMINAL_STATES:
            raise CatcherError(
                Result.LAUNCH_FAILED,
                f"A Oracle aceitou a criação, mas a instância {current.id} foi para {state}. "
                "Verifique o Work Request no console.",
            )
        if now() >= deadline:
            log(
                f"VM {current.id} ainda em {state} após {timeout}s. A próxima execução vai "
                "confirmar o estado sem criar outra.",
                "warning",
            )
            return Result.PROVISIONING
        sleep(poll_interval)
        current = gateway.get_instance(current.id)
        log(f"Estado atual: {current.lifecycle_state}")


def _record(report: Optional[dict], instance: InstanceInfo) -> None:
    """Guarda OCID/estado da VM para os outputs do workflow (aviso por issue)."""
    if report is not None:
        report["instance_id"] = instance.id
        report["instance_state"] = instance.lifecycle_state


def run(settings: Settings, gateway: Gateway,
        sleep: Optional[Callable[[float], None]] = None,
        now: Optional[Callable[[], float]] = None,
        report: Optional[dict] = None) -> Result:
    sleep = sleep or time.sleep
    now = now or time.time
    # 1. Região: Always Free só vale na home region.
    home = gateway.home_region()
    if home is not None and home != settings.region:
        raise CatcherError(
            Result.CONFIG_ERROR,
            f"OCI_REGION ({settings.region}) não é a home region da tenancy ({home}). "
            "Instâncias Always Free só podem ser criadas na home region.",
        )

    # 2. Idempotência: a VM alvo já existe? (inclui PROVISIONING)
    compartments = gateway.compartments_to_scan(settings.compartment_ocid)
    all_instances: list[InstanceInfo] = []
    for compartment in compartments:
        all_instances.extend(gateway.list_instances(compartment))
    # Procura na tenancy toda (não só no compartment alvo): mais conservador contra duplicatas.
    existing = find_existing_target(all_instances, settings)
    if existing is not None:
        _record(report, existing)
        return report_existing(existing)

    # 3. Proteção Always Free (A1 + armazenamento).
    ads = gateway.availability_domains()
    storage = sum(gateway.block_storage_gb(c, ads) for c in compartments)
    check_free_tier(all_instances, storage, settings)

    # 4. Rede e imagem.
    subnet = gateway.get_subnet(settings.subnet_ocid)
    if settings.assign_public_ip and subnet.prohibit_public_ip:
        raise CatcherError(
            Result.CONFIG_ERROR,
            "A subnet é privada (prohibit public IP). Use uma subnet pública ou ASSIGN_PUBLIC_IP=false.",
        )
    ad = pick_availability_domain(settings, ads, subnet, now)

    if settings.image_ocid:
        image_id = settings.image_ocid
        image_name = gateway.validate_image(image_id, A1_SHAPE)
    else:
        image_id, image_name = gateway.find_image(settings.image_os, settings.image_os_version, A1_SHAPE)
    log(f"Imagem: {image_name} (compatível com {A1_SHAPE})")
    log(f"Availability domain: {ad}")

    request = LaunchRequest(
        compartment_id=settings.compartment_ocid,
        availability_domain=ad,
        subnet_id=settings.subnet_ocid,
        image_id=image_id,
        display_name=settings.display_name,
        ocpus=settings.ocpus,
        memory_gb=settings.memory_gb,
        boot_volume_gb=settings.boot_volume_gb,
        ssh_public_key=settings.ssh_public_key,
        assign_public_ip=settings.assign_public_ip,
        retry_token=settings.retry_token,
    )

    if settings.dry_run:
        log(
            f"DRY RUN: validações OK. Seria criada '{settings.display_name}' "
            f"({settings.ocpus:g} OCPU / {settings.memory_gb:g} GB / boot {settings.boot_volume_gb} GB). "
            "Nenhuma instância foi criada.",
            "notice",
        )
        return Result.DRY_RUN

    # 5. Uma única tentativa de criação.
    log(f"Tentando criar '{settings.display_name}' ({settings.ocpus:g} OCPU / {settings.memory_gb:g} GB)...")
    instance = gateway.launch(request)
    log(f"Oracle aceitou a criação: {instance.id} (estado {instance.lifecycle_state})", "notice")

    # 6. Só considera concluído quando RUNNING.
    return wait_for_running(gateway, instance, settings.running_wait_seconds, sleep, now, report=report)


# ---------------------------------------------------------------------------
# Implementação real com o SDK oficial (oci)
# ---------------------------------------------------------------------------


class OciGateway:
    def __init__(self, settings: Settings):
        import oci

        self._oci = oci
        self._settings = settings
        self._skipped: set[str] = set()
        config = {
            "user": settings.user_ocid,
            "tenancy": settings.tenancy_ocid,
            "fingerprint": settings.fingerprint,
            "key_content": settings.private_key,
            "region": settings.region,
        }
        if settings.private_key_passphrase:
            config["pass_phrase"] = settings.private_key_passphrase
        oci.config.validate_config(config)

        # Leituras: retry curto com backoff + jitter (429/5xx/rede), limitado a ~60 s.
        self._read_retry = oci.retry.RetryStrategyBuilder(
            max_attempts_check=True,
            max_attempts=4,
            total_elapsed_time_check=True,
            total_elapsed_time_seconds=60,
            retry_max_wait_between_calls_seconds=15,
            backoff_type=oci.retry.BACKOFF_DECORRELATED_JITTER_VALUE,
        ).get_retry_strategy()
        kwargs = {"retry_strategy": self._read_retry, "timeout": (10, 60)}
        self._compute = oci.core.ComputeClient(config, **kwargs)
        self._network = oci.core.VirtualNetworkClient(config, **kwargs)
        self._storage = oci.core.BlockstorageClient(config, **kwargs)
        self._identity = oci.identity.IdentityClient(config, **kwargs)

    def _all(self, fn, *args, **kwargs):
        return self._oci.pagination.list_call_get_all_results(fn, *args, **kwargs).data

    def home_region(self) -> Optional[str]:
        try:
            subs = self._identity.list_region_subscriptions(self._settings.tenancy_ocid).data
        except self._oci.exceptions.ServiceError as exc:
            if exc.status == 404:
                log("Sem permissão para ler as regiões assinadas; pulando a checagem de home region.", "warning")
                return None
            raise
        for sub in subs:
            if sub.is_home_region:
                return sub.region_name
        return None

    def availability_domains(self) -> list[str]:
        return [ad.name for ad in self._identity.list_availability_domains(self._settings.tenancy_ocid).data]

    def compartments_to_scan(self, target: str) -> list[str]:
        """Compartments onde procurar instâncias/volumes (o limite Always Free é da tenancy toda)."""
        tenancy = self._settings.tenancy_ocid
        try:
            subtree = self._all(
                self._identity.list_compartments,
                tenancy,
                compartment_id_in_subtree=True,
                access_level="ACCESSIBLE",
                lifecycle_state="ACTIVE",
            )
        except self._oci.exceptions.ServiceError as exc:
            if exc.status == 404:
                log(
                    "Sem permissão para listar compartments; a proteção Always Free vai olhar só o "
                    "compartment alvo.",
                    "warning",
                )
                return [target]
            raise
        ids = [tenancy] + [c.id for c in subtree]
        if target not in ids:
            ids.append(target)
        return ids

    def _warn_skipped(self, compartment_id: str) -> None:
        if compartment_id not in self._skipped:
            self._skipped.add(compartment_id)
            log(
                "Sem permissão de leitura em um compartment fora do alvo; ele não entra na proteção "
                "Always Free. Veja as políticas 'inspect ... in tenancy' no README.",
                "warning",
            )

    def _to_info(self, inst) -> InstanceInfo:
        shape_config = getattr(inst, "shape_config", None)
        return InstanceInfo(
            id=inst.id,
            display_name=inst.display_name or "",
            lifecycle_state=inst.lifecycle_state or "",
            shape=inst.shape or "",
            ocpus=float(getattr(shape_config, "ocpus", 0) or 0),
            memory_gb=float(getattr(shape_config, "memory_in_gbs", 0) or 0),
            compartment_id=inst.compartment_id or "",
            freeform_tags=dict(inst.freeform_tags or {}),
        )

    def list_instances(self, compartment_id: str) -> list[InstanceInfo]:
        try:
            items = self._all(self._compute.list_instances, compartment_id)
        except self._oci.exceptions.ServiceError as exc:
            if exc.status == 404 and compartment_id != self._settings.compartment_ocid:
                self._warn_skipped(compartment_id)
                return []
            raise
        return [self._to_info(i) for i in items]

    def block_storage_gb(self, compartment_id: str, availability_domains: list[str]) -> int:
        total = 0
        try:
            for ad in availability_domains:
                for bv in self._all(self._storage.list_boot_volumes,
                                    availability_domain=ad, compartment_id=compartment_id):
                    if bv.lifecycle_state not in VOLUME_GONE_STATES:
                        total += int(bv.size_in_gbs or 0)
            for vol in self._all(self._storage.list_volumes, compartment_id=compartment_id):
                if vol.lifecycle_state not in VOLUME_GONE_STATES:
                    total += int(vol.size_in_gbs or 0)
        except self._oci.exceptions.ServiceError as exc:
            if exc.status == 404 and compartment_id != self._settings.compartment_ocid:
                self._warn_skipped(compartment_id)
                return 0
            raise
        return total

    def get_subnet(self, subnet_id: str) -> SubnetInfo:
        subnet = self._network.get_subnet(subnet_id).data
        return SubnetInfo(
            id=subnet.id,
            prohibit_public_ip=bool(subnet.prohibit_public_ip_on_vnic),
            availability_domain=subnet.availability_domain,
        )

    def find_image(self, os_name: str, os_version: str, shape: str) -> tuple[str, str]:
        # ListImages devolve as imagens da plataforma (Oracle) + as custom do compartment.
        images = self._all(
            self._compute.list_images,
            self._settings.compartment_ocid,
            operating_system=os_name,
            operating_system_version=os_version,
            shape=shape,
            lifecycle_state="AVAILABLE",
            sort_by="TIMECREATED",
            sort_order="DESC",
        )
        candidates = [
            img for img in images
            if "aarch64" in (img.display_name or "").lower()
            and "minimal" not in (img.display_name or "").lower()
            and "gpu" not in (img.display_name or "").lower()
        ]
        if not candidates:
            raise CatcherError(
                Result.CONFIG_ERROR,
                f"Nenhuma imagem ARM64 (aarch64) '{os_name} {os_version}' compatível com {shape} "
                "encontrada. Defina OCI_IMAGE_OCID manualmente.",
            )
        image = candidates[0]
        return image.id, image.display_name

    def validate_image(self, image_id: str, shape: str) -> str:
        image = self._compute.get_image(image_id).data
        # Lança 404 se a imagem não for compatível com o shape.
        self._compute.get_image_shape_compatibility_entry(image_id, shape)
        return image.display_name or image_id

    def launch(self, request: LaunchRequest) -> InstanceInfo:
        models = self._oci.core.models
        details = models.LaunchInstanceDetails(
            compartment_id=request.compartment_id,
            availability_domain=request.availability_domain,
            display_name=request.display_name,
            shape=A1_SHAPE,
            shape_config=models.LaunchInstanceShapeConfigDetails(
                ocpus=request.ocpus, memory_in_gbs=request.memory_gb
            ),
            source_details=models.InstanceSourceViaImageDetails(
                image_id=request.image_id, boot_volume_size_in_gbs=request.boot_volume_gb
            ),
            create_vnic_details=models.CreateVnicDetails(
                subnet_id=request.subnet_id, assign_public_ip=request.assign_public_ip
            ),
            metadata={"ssh_authorized_keys": request.ssh_public_key},
            freeform_tags={MANAGED_TAG_KEY: MANAGED_TAG_VALUE},
        )
        kwargs = {"retry_strategy": self._oci.retry.NoneRetryStrategy()}
        if request.retry_token:
            kwargs["opc_retry_token"] = request.retry_token
        return self._to_info(self._compute.launch_instance(details, **kwargs).data)

    def get_instance(self, instance_id: str) -> InstanceInfo:
        return self._to_info(self._compute.get_instance(instance_id).data)


# ---------------------------------------------------------------------------
# Entrada
# ---------------------------------------------------------------------------


def write_outputs(result: Result, report: Optional[dict] = None) -> None:
    report = report or {}
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"result={result.value}\n")
            fh.write(f"done={'true' if result in DONE_RESULTS else 'false'}\n")
            # OCID e estado da VM (não são credenciais). Valores validados para não quebrar o arquivo.
            for key in ("instance_id", "instance_state"):
                value = str(report.get(key, ""))
                if re.fullmatch(r"[A-Za-z0-9._:-]*", value):
                    fh.write(f"{key}={value}\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"### Oracle ARM catcher\n\nResultado: `{result.value}`\n")


def main(environ: Optional[dict] = None,
         gateway_factory: Callable[[Settings], Gateway] = OciGateway) -> int:
    report: dict = {}
    try:
        settings = load_settings(environ)
        log(
            f"Região {settings.region} | shape {A1_SHAPE} | {settings.ocpus:g} OCPU / "
            f"{settings.memory_gb:g} GB / boot {settings.boot_volume_gb} GB | nome '{settings.display_name}'"
        )
        result = run(settings, gateway_factory(settings), report=report)
    except Exception as exc:  # noqa: BLE001 - classificamos tudo em Result
        result, message = describe_exception(exc)
        level = "error" if EXIT_CODES[result] else "warning"
        if result is Result.NO_CAPACITY:
            message = "Sem capacidade (Out of host capacity). Nova tentativa no próximo agendamento."
            level = "notice"
        elif result is Result.RATE_LIMITED:
            message = "OCI respondeu 429 (TooManyRequests). Aguardando o próximo agendamento (backoff)."
        log(message, level)
    log(f"Resultado: {result.value}")
    write_outputs(result, report)
    return EXIT_CODES[result]


if __name__ == "__main__":
    sys.exit(main())
