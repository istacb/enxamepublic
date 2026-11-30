#!/usr/bin/env python3
"""
core/machine.py — Coletor de "dados vivos" da máquina (análogo a /cockpit e /dados do jarvis)

Expõe via endpoint HTTP local (apenas 127.0.0.1) o estado da máquina:
- CPU: núcleos, carga 1m/5m, uso %
- Memória: total, livre, uso %
- Discos: dispositivo, tamanho, usado, livre, uso %, montagem
- Temperaturas (sensors / /sys/class/thermal)
- Containers (docker ps, se disponível)
- Serviços (systemctl is-active para ssh, docker, ollama, cockpit, tailscaled, etc.)
- Portas abertas (ss)
- Modelos Ollama instalados (ollama list)
- Ferramentas disponíveis (ffmpeg, imagemagick, etc.)

Saída: JSON simples, servido apenas em localhost.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import psutil

logger = logging.getLogger("enxame.machine")


@dataclass
class CPUInfo:
    cores_physical: int
    cores_logical: int
    load_1m: float
    load_5m: float
    load_15m: float
    usage_percent: float
    freq_current_mhz: float | None = None
    freq_max_mhz: float | None = None


@dataclass
class MemoryInfo:
    total_gb: float
    available_gb: float
    used_gb: float
    usage_percent: float
    swap_total_gb: float = 0.0
    swap_used_gb: float = 0.0
    swap_percent: float = 0.0


@dataclass
class DiskInfo:
    device: str
    mountpoint: str
    fstype: str
    total_gb: float
    used_gb: float
    free_gb: float
    usage_percent: float


@dataclass
class TemperatureInfo:
    label: str
    current_c: float
    high_c: float | None = None
    critical_c: float | None = None


@dataclass
class ContainerInfo:
    id: str
    name: str
    image: str
    status: str
    ports: list[str] = field(default_factory=list)


@dataclass
class ServiceInfo:
    name: str
    active: bool
    enabled: bool | None = None


@dataclass
class PortInfo:
    protocol: str
    local_address: str
    local_port: int
    remote_address: str
    remote_port: int
    state: str
    pid: int | None = None
    process_name: str | None = None


@dataclass
class OllamaModelInfo:
    name: str
    size_mb: float
    digest: str
    modified_at: str
    details: dict = field(default_factory=dict)


@dataclass
class ToolInfo:
    name: str
    available: bool
    version: str | None = None
    path: str | None = None


@dataclass
class MachineSnapshot:
    """Snapshot completo do estado da máquina."""
    timestamp: str
    hostname: str
    platform: str
    platform_version: str
    arch: str
    cpu: CPUInfo
    memory: MemoryInfo
    disks: list[DiskInfo]
    temperatures: list[TemperatureInfo]
    containers: list[ContainerInfo]
    services: list[ServiceInfo]
    ports: list[PortInfo]
    ollama_models: list[OllamaModelInfo]
    tools: list[ToolInfo]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# =============================================================================
# Coletores individuais
# =============================================================================

def collect_cpu() -> CPUInfo:
    """Coleta informações de CPU."""
    try:
        load = psutil.getloadavg()
    except Exception:
        load = (0.0, 0.0, 0.0)

    try:
        freq = psutil.cpu_freq()
        freq_current = freq.current if freq else None
        freq_max = freq.max if freq else None
    except Exception:
        freq_current = freq_max = None

    return CPUInfo(
        cores_physical=psutil.cpu_count(logical=False) or 1,
        cores_logical=psutil.cpu_count(logical=True) or 1,
        load_1m=round(load[0], 2),
        load_5m=round(load[1], 2),
        load_15m=round(load[2], 2),
        usage_percent=round(psutil.cpu_percent(interval=0.1), 1),
        freq_current_mhz=round(freq_current, 1) if freq_current else None,
        freq_max_mhz=round(freq_max, 1) if freq_max else None,
    )


def collect_memory() -> MemoryInfo:
    """Coleta informações de memória."""
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()

    return MemoryInfo(
        total_gb=round(mem.total / (1024**3), 2),
        available_gb=round(mem.available / (1024**3), 2),
        used_gb=round(mem.used / (1024**3), 2),
        usage_percent=round(mem.percent, 1),
        swap_total_gb=round(swap.total / (1024**3), 2),
        swap_used_gb=round(swap.used / (1024**3), 2),
        swap_percent=round(swap.percent, 1),
    )


def collect_disks() -> list[DiskInfo]:
    """Coleta informações de discos/partições montadas."""
    disks = []
    for part in psutil.disk_partitions(all=False):
        try:
            usage = psutil.disk_usage(part.mountpoint)
            disks.append(DiskInfo(
                device=part.device,
                mountpoint=part.mountpoint,
                fstype=part.fstype or "unknown",
                total_gb=round(usage.total / (1024**3), 2),
                used_gb=round(usage.used / (1024**3), 2),
                free_gb=round(usage.free / (1024**3), 2),
                usage_percent=round((usage.used / usage.total) * 100, 1) if usage.total > 0 else 0.0,
            ))
        except (PermissionError, OSError):
            continue
    return disks


def collect_temperatures() -> list[TemperatureInfo]:
    """Coleta temperaturas via psutil (Linux) ou sensores."""
    temps = []
    try:
        if hasattr(psutil, "sensors_temperatures"):
            for label, entries in psutil.sensors_temperatures().items():
                for entry in entries:
                    temps.append(TemperatureInfo(
                        label=f"{label}: {entry.label}" if entry.label else label,
                        current_c=round(entry.current, 1),
                        high_c=round(entry.high, 1) if entry.high else None,
                        critical_c=round(entry.critical, 1) if entry.critical else None,
                    ))
    except Exception:
        pass

    # Fallback: /sys/class/thermal (Linux)
    if not temps and platform.system() == "Linux":
        thermal_path = Path("/sys/class/thermal")
        if thermal_path.exists():
            for zone in thermal_path.glob("thermal_zone*"):
                try:
                    temp_file = zone / "temp"
                    type_file = zone / "type"
                    if temp_file.exists():
                        temp_raw = int(temp_file.read_text().strip())
                        temp_c = temp_raw / 1000.0
                        ttype = type_file.read_text().strip() if type_file.exists() else "unknown"
                        temps.append(TemperatureInfo(
                            label=ttype,
                            current_c=round(temp_c, 1),
                        ))
                except Exception:
                    continue

    return temps


def collect_containers() -> list[ContainerInfo]:
    """Coleta containers rodando via docker ps."""
    containers = []
    if not shutil.which("docker"):
        return containers

    try:
        result = subprocess.run(
            ["docker", "ps", "--format", "json"],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode == 0:
            for line in result.stdout.strip().split("\n"):
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    ports = []
                    if data.get("Ports"):
                        ports = [p.strip() for p in data["Ports"].split(",")]
                    containers.append(ContainerInfo(
                        id=data.get("ID", "")[:12],
                        name=data.get("Names", ""),
                        image=data.get("Image", ""),
                        status=data.get("Status", ""),
                        ports=ports,
                    ))
                except json.JSONDecodeError:
                    continue
    except Exception as e:
        logger.debug(f"Erro ao coletar containers: {e}")

    return containers


def collect_services() -> list[ServiceInfo]:
    """Coleta status de serviços importantes via systemctl."""
    services = []
    target_services = [
        "ssh", "sshd", "docker", "ollama", "cockpit", "tailscaled",
        "systemd-resolved", "systemd-timesyncd", "NetworkManager",
        "enxame", "enxame-bee"
    ]

    if not shutil.which("systemctl"):
        return services

    for svc in target_services:
        try:
            # Verifica se está ativo
            result_active = subprocess.run(
                ["systemctl", "is-active", svc],
                capture_output=True, text=True, timeout=5
            )
            active = result_active.stdout.strip() == "active"

            # Verifica se está habilitado no boot
            result_enabled = subprocess.run(
                ["systemctl", "is-enabled", svc],
                capture_output=True, text=True, timeout=5
            )
            enabled_out = result_enabled.stdout.strip()
            enabled = enabled_out == "enabled" if enabled_out else None

            services.append(ServiceInfo(
                name=svc,
                active=active,
                enabled=enabled,
            ))
        except Exception:
            services.append(ServiceInfo(name=svc, active=False, enabled=None))

    return services


def collect_ports() -> list[PortInfo]:
    """Coleta portas abertas via ss (Linux) ou netstat/lsof."""
    ports = []

    # Tenta ss (Linux moderno)
    if shutil.which("ss"):
        try:
            result = subprocess.run(
                ["ss", "-tulnp"],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0:
                for line in result.stdout.strip().split("\n")[1:]:  # pula header
                    parts = line.split()
                    if len(parts) < 5:
                        continue
                    proto = parts[0]
                    state = parts[1]
                    local = parts[4]
                    pid_proc = parts[6] if len(parts) > 6 else ""

                    # Parse local address:port
                    local_addr = "0.0.0.0"
                    local_port = 0
                    if ":" in local:
                        local_addr, port_str = local.rsplit(":", 1)
                        try:
                            local_port = int(port_str)
                        except ValueError:
                            pass

                    # Parse PID/process
                    pid = None
                    proc_name = None
                    if "pid=" in pid_proc:
                        import re
                        m = re.search(r"pid=(\d+)", pid_proc)
                        if m:
                            pid = int(m.group(1))
                        m = re.search(r'"([^"]+)"', pid_proc)
                        if m:
                            proc_name = m.group(1)

                    ports.append(PortInfo(
                        protocol=proto.upper(),
                        local_address=local_addr,
                        local_port=local_port,
                        remote_address="0.0.0.0",
                        remote_port=0,
                        state=state,
                        pid=pid,
                        process_name=proc_name,
                    ))
        except Exception as e:
            logger.debug(f"Erro ao coletar portas via ss: {e}")

    # Fallback: netstat
    elif shutil.which("netstat"):
        try:
            result = subprocess.run(
                ["netstat", "-tulnp"],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0:
                for line in result.stdout.strip().split("\n")[2:]:  # pula headers
                    parts = line.split()
                    if len(parts) < 7:
                        continue
                    proto = parts[0]
                    local = parts[3]
                    pid_proc = parts[6] if len(parts) > 6 else ""

                    local_addr = "0.0.0.0"
                    local_port = 0
                    if ":" in local:
                        local_addr, port_str = local.rsplit(":", 1)
                        try:
                            local_port = int(port_str)
                        except ValueError:
                            pass

                    pid = None
                    proc_name = None
                    if "/" in pid_proc:
                        pid_str, proc_name = pid_proc.split("/", 1)
                        try:
                            pid = int(pid_str)
                        except ValueError:
                            pass

                    ports.append(PortInfo(
                        protocol=proto.upper(),
                        local_address=local_addr,
                        local_port=local_port,
                        remote_address="0.0.0.0",
                        remote_port=0,
                        state="LISTEN" if "LISTEN" in line else "UNKNOWN",
                        pid=pid,
                        process_name=proc_name,
                    ))
        except Exception as e:
            logger.debug(f"Erro ao coletar portas via netstat: {e}")

    return ports


async def collect_ollama_models() -> list[OllamaModelInfo]:
    """Coleta modelos Ollama instalados via ollama list."""
    models = []
    if not shutil.which("ollama"):
        return models

    try:
        result = subprocess.run(
            ["ollama", "list", "--format", "json"],
            capture_output=True, text=True, timeout=15
        )
        if result.returncode == 0:
            for line in result.stdout.strip().split("\n"):
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    models.append(OllamaModelInfo(
                        name=data.get("Name", ""),
                        size_mb=round(data.get("Size", 0) / (1024**2), 1),
                        digest=data.get("Digest", ""),
                        modified_at=data.get("ModifiedAt", ""),
                        details=data.get("Details", {}),
                    ))
                except json.JSONDecodeError:
                    continue
    except Exception as e:
        logger.debug(f"Erro ao coletar modelos Ollama: {e}")

    return models


def collect_tools() -> list[ToolInfo]:
    """Verifica ferramentas disponíveis no PATH."""
    tools_to_check = [
        "ffmpeg", "ffprobe", "imagemagick", "convert", "magick",
        "tesseract", "pandoc", "curl", "wget", "jq", "yq",
        "git", "docker", "ollama", "python3", "node", "npm",
        "nvidia-smi", "rocm-smi", "lspci", "lsusb",
        "htop", "btop", "ncdu", "fzf", "rg", "fd",
    ]

    tools = []
    for tool in tools_to_check:
        path = shutil.which(tool)
        available = path is not None
        version = None

        if available:
            # Tenta obter versão
            version_cmds = {
                "ffmpeg": ["ffmpeg", "-version"],
                "ffprobe": ["ffprobe", "-version"],
                "imagemagick": ["convert", "-version"],
                "convert": ["convert", "-version"],
                "magick": ["magick", "-version"],
                "tesseract": ["tesseract", "--version"],
                "pandoc": ["pandoc", "--version"],
                "curl": ["curl", "--version"],
                "wget": ["wget", "--version"],
                "jq": ["jq", "--version"],
                "yq": ["yq", "--version"],
                "git": ["git", "--version"],
                "docker": ["docker", "--version"],
                "ollama": ["ollama", "--version"],
                "python3": ["python3", "--version"],
                "node": ["node", "--version"],
                "npm": ["npm", "--version"],
                "nvidia-smi": ["nvidia-smi", "--version"],
            }
            cmd = version_cmds.get(tool)
            if cmd:
                try:
                    result = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
                    if result.returncode == 0:
                        # Pega primeira linha
                        version = result.stdout.split("\n")[0].strip()
                except Exception:
                    pass

        tools.append(ToolInfo(
            name=tool,
            available=available,
            version=version,
            path=path,
        ))

    return tools


# =============================================================================
# Função principal: snapshot completo
# =============================================================================

async def get_machine_snapshot() -> MachineSnapshot:
    """
    Retorna snapshot completo do estado da máquina.
    Executa coletores em paralelo onde possível.
    """
    import datetime

    # Coletores síncronos rápidos
    cpu = collect_cpu()
    memory = collect_memory()
    disks = collect_disks()
    temps = collect_temperatures()
    containers = collect_containers()
    services = collect_services()
    ports = collect_ports()
    tools = collect_tools()

    # Coletor assíncrono (Ollama)
    ollama_models = await collect_ollama_models()

    return MachineSnapshot(
        timestamp=datetime.datetime.now(datetime.UTC).isoformat(),
        hostname=platform.node(),
        platform=platform.system(),
        platform_version=platform.version(),
        arch=platform.machine(),
        cpu=cpu,
        memory=memory,
        disks=disks,
        temperatures=temps,
        containers=containers,
        services=services,
        ports=ports,
        ollama_models=ollama_models,
        tools=tools,
    )


# =============================================================================
# CLI para teste direto
# =============================================================================

async def main():
    """Executa snapshot e imprime JSON no stdout."""
    import logging
    logging.basicConfig(level=logging.INFO)

    snapshot = await get_machine_snapshot()
    print(json.dumps(snapshot.to_dict(), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())