"""Vast.ai Serverless: Ideogram 4.6 edit endpoint + workergroup kurulumu.

Akis (canli Qwen kurulumundan dogrulanmis desen):
  1. provisioning.sh gist'i olusturulur/guncellenir (gh CLI ile).
  2. Template (ozel) yaratilir: vastai/comfy imaji + env (PYWORKER_REPO,
     BENCHMARK_JSON_PATH, PROVISIONING_SCRIPT, HF_TOKEN, COMFYUI_VERSION).
  3. Endpoint yaratilir: min_load=0, cold_workers=0, max_workers=6,
     inactivity_timeout=300; her worker 1 is (1/6 = 6 eszamanli gorsel).
  4. Workergroup: template hash + search_params (GB birimi!).

TUZAKLAR (bkz. vast-serverless-yeniden-kurulum notu):
  - workergroup search_params icinde gpu_ram BIRIMI GB'dir
    (`gpu_ram>=24`); template extra_filters icinde MB'dir (`24000`).
    Iksi karistirilirsa hicbir worker bulunamaz.
  - Template edit her seferinde YENI ID/hash uretir (DELETE yok); bu betik
    her calistirmada yeni template yaratir ve workergroup'u ona baglar.
  - Provisioning gist'i silinirse template olur; gist canli tutulmalidir.
  - Provisioning degisikligi calisan instance'a rolling update ile ISLEMEZ;
    instance gercekten destroy edilmelidir (DELETE /api/v0/instances/{id}/).

Kullanim:
  HF_TOKEN=hf_... python deploy_serverless.py --dry-run      # sadece payload'lar
  HF_TOKEN=hf_... python deploy_serverless.py                # gercek kurulum
  python deploy_serverless.py --provisioning-url <gist-raw>  # gist adimi atlanir

Vast API anahtari: --vast-key / VAST_API_KEY env / .tmp/vast_key.txt.
HF token: --hf-token / HF_TOKEN env. Token template env'e yazilir (ozel
template, yalniz hesap sahibi gorur); urunu dagitmayin, gerekirse dondurun.
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parent
DEFAULT_PYWORKER_REPO = "https://github.com/Lastiottech/ideogram46-pyworker"


def read_vast_key(cli_value: str | None) -> str:
    if cli_value:
        return cli_value.strip()
    if os.getenv("VAST_API_KEY"):
        return os.environ["VAST_API_KEY"].strip()
    candidate = WORKSPACE / ".tmp" / "vast_key.txt"
    if candidate.is_file():
        return candidate.read_text(encoding="utf-8").strip()
    sys.exit("Vast API anahtari bulunamadi: --vast-key, VAST_API_KEY veya .tmp/vast_key.txt")


def read_hf_token(cli_value: str | None) -> str:
    token = (cli_value or os.getenv("HF_TOKEN") or "").strip()
    if not token:
        sys.exit("HF token bulunamadi: --hf-token veya HF_TOKEN env (gated repolar icin zorunlu)")
    return token


def ensure_gist(dry_run: bool) -> str:
    """provisioning.sh'i gist olarak yayinla; raw URL dondur."""
    desc = "Ideogram 4.6 ComfyUI provisioning (manken giydirme, Vast serverless)"
    if dry_run:
        print(f"[dry-run] gh gist create provisioning.sh --desc {desc!r}")
        return "https://gist.githubusercontent.com/Lastiottech/DRYRUN/raw/provisioning.sh"
    proc = subprocess.run(
        ["gh", "gist", "create", str(HERE / "provisioning.sh"), "--desc", desc],
        capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != 0:
        sys.exit(f"gh gist create basarisiz:\n{proc.stderr.strip()}\n"
                 "Manuel yayinlayip --provisioning-url ile tekrar deneyin.")
    gist_url = proc.stdout.strip()
    gist_id = gist_url.rstrip("/").split("/")[-1]
    raw = f"https://gist.githubusercontent.com/{gist_url.split('/')[-2]}/{gist_id}/raw/provisioning.sh"
    print("gist:", gist_url)
    return raw


def api(key: str, method: str, path: str, body=None, dry_run: bool = False):
    if dry_run:
        print(f"[dry-run] {method} {path}")
        print(json.dumps(body, indent=2, ensure_ascii=False)[:3000])
        return {}
    url = "https://console.vast.ai" + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            out = json.load(r)
            print(method, path, "OK", json.dumps(out)[:500])
            return out
    except urllib.error.HTTPError as e:
        print(method, path, "HTTP", e.code, e.read().decode()[:1000], file=sys.stderr)
        raise


def find_template(key: str, name: str):
    q = urllib.parse.quote(json.dumps({"name": {"eq": name}}))
    cols = urllib.parse.quote(json.dumps(["id", "hash_id"]))
    req = urllib.request.Request(
        f"https://console.vast.ai/api/v0/template?select_filters={q}&select_cols={cols}",
        headers={"Authorization": "Bearer " + key})
    with urllib.request.urlopen(req, timeout=30) as r:
        templates = json.load(r).get("templates", [])
    return templates[0] if templates else None


def main():
    ap = argparse.ArgumentParser(description="Ideogram 4.6 serverless deploy")
    ap.add_argument("--endpoint-name", default="uts-ideogram46")
    ap.add_argument("--template-name", default="Ideogram 4.6 dev ComfyUI (Serverless)")
    ap.add_argument("--pyworker-repo", default=DEFAULT_PYWORKER_REPO)
    ap.add_argument("--pyworker-ref", default="main")
    ap.add_argument("--provisioning-url", default=None, help="gist adimini atla, hazir raw URL kullan")
    ap.add_argument("--vast-key", default=None)
    ap.add_argument("--hf-token", default=None)
    ap.add_argument("--extra-search-params", default="", help='or. "disk_space>=80" gibi ek filtreler')
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    key = "" if args.dry_run else read_vast_key(args.vast_key)
    hf_token = read_hf_token(args.hf_token) if not args.dry_run else (args.hf_token or "hf_DRYRUN")
    prov_url = args.provisioning_url or ensure_gist(args.dry_run)

    masked_hf = hf_token[:6] + "***" if hf_token else ""

    # 1) Template. NOT: gpu_ram extra_filters'te MB, search_params'te GB!
    template = {
        "name": args.template_name,
        "desc": ("Ideogram 4.6 dev ComfyUI tek-dosya (int8) + Qwen3-VL-8B + Magic Prompt LoRA "
                 "+ flux2-vae; coklu referansli manken giydirme (image edit); "
                 "PYWORKER_REPO uzerinden ideogram46 pyworker"),
        "image": "vastai/comfy",
        "tag": "@vastai-automatic-tag",
        "env": " ".join([
            "-p 3000:3000",
            "-e COMFYUI_VERSION=latest",
            '-e COMFYUI_ARGS="--disable-auto-launch --port 18188 --disable-xformers"',
            "-e BENCHMARK_JSON_PATH=/workspace/ideogram_benchmark.json",
            "-e PROVISIONING_SCRIPT=" + prov_url,
            "-e PYWORKER_REPO=" + args.pyworker_repo,
            "-e PYWORKER_REF=" + args.pyworker_ref,
            "-e HF_TOKEN=" + hf_token,
        ]),
        "onstart": "\n".join([
            "export SERVERLESS=true",
            "export BACKEND=comfyui-json",
            'export COMFYUI_API_BASE="http://localhost:18188"',
            "export MODEL_LOG=/var/log/portal/comfyui.log;",
            "entrypoint.sh &",
            'wget -O - "https://raw.githubusercontent.com/vast-ai/pyworker/main/start_server.sh" | bash',
        ]),
        "runtype": "ssh",
        "use_ssh": True,
        "ssh_direct": True,
        "docker_login_repo": "",
        "docker_login_user": "",
        "docker_login_pass": "",
        # Ada Lovelace (890) ve Blackwell (>=1000) FP8 hizlandirma; RTX 3090 (860) haric.
        # RTX 4090 (24GB) / 5090 (32GB) oncelikli, L40S / RTX 6000 Ada (48GB) alternatif.
        "extra_filters": {
            "cpu_arch": {"in": ["amd64"]},
            "cuda_max_good": {"gte": 12.4},
            "compute_cap": {"gte": 890},
            "num_gpus": {"in": [1]},
            "gpu_ram": {"gte": 24000},
        },
        "recommended_disk_space": 80,
        "private": True,
    }
    print("HF_TOKEN (maskeli):", masked_hf)
    tpl = api(key, "POST", "/api/v0/template", template, dry_run=args.dry_run)
    tid = tpl.get("id")
    thash = tpl.get("hash_id")
    if not tid and not args.dry_run:
        found = find_template(key, template["name"])
        if not found:
            sys.exit("template bulunamadi (olusturma yaniti ID dondurmedi)")
        tid, thash = found["id"], found["hash_id"]
        print("mevcut template kullanildi:", tid, thash)
    if args.dry_run:
        tid, thash = "<dry-run>", "<dry-run-hash>"

    # 2) Endpoint: 0-5 makine. Bosken 0 (ucret yok), is varken kuyruk
    # suresi 10 sn'yi asarsa 6'ya kadar acilir; 300 sn bos kalirsa kapanir.
    # 1/6 kurali: her worker tek gorsel uretir, 6 makine = 6 eszamanli is.
    endpoint = api(key, "POST", "/api/v0/endptjobs", {
        "endpoint_name": args.endpoint_name,
        "min_load": 0,
        "min_cold_load": 0,
        "target_util": 0.85,
        "cold_mult": 1.0,
        "cold_workers": 0,
        "max_workers": 6,
        "max_queue_time": 20.0,
        "target_queue_time": 10.0,
        "inactivity_timeout": 300.0,
        "endpoint_state": "active",
    }, dry_run=args.dry_run)
    eid = endpoint.get("result", "<dry-run>")
    if args.dry_run:
        eid = "<dry-run>"

    # 3) Workergroup. search_params gpu_ram GB birimindedir (24, 24000 DEGIL).
    search = "gpu_ram>=24 num_gpus=1 compute_cap>=890 cuda_max_good>=12.4 reliability2>=0.9 rentable=true verified=true disk_space>=80"
    if args.extra_search_params:
        search += " " + args.extra_search_params
    wg = api(key, "POST", "/api/v0/workergroups", {
        "endpoint_id": eid,
        "template_hash": thash,
        "search_params": search,
        "gpu_ram": 24,
    }, dry_run=args.dry_run)

    created = {
        "template_id": tid, "template_hash": thash,
        "endpoint_id": eid, "endpoint_name": args.endpoint_name,
        "provisioning_url": prov_url, "pyworker_repo": args.pyworker_repo,
        "workergroup": wg,
    }
    out = WORKSPACE / ".tmp" / "ideogram46_created.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(created, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(created, indent=2, ensure_ascii=False)[:1500])
    print("\nSonraki adim: endpoint api_key'ini Vast konsolundan alip")
    print("  VAST_ENDPOINT_KEY=<anahtar> python test_request.py --model-image <manken> --product-image <urun>")


if __name__ == "__main__":
    main()
