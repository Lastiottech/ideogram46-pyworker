"""Ideogram 4.6 manken giydirme test istemcisi (Vast Serverless).

Ornekler:
  # Gercek istek (manken + urun dosyalariyla):
  python test_request.py --model-image manken.png --product-image urun.png \
      --out katalog_ornek.png

  # URL'lerle, magic prompt kapali, sabit boyut/seed:
  python test_request.py --model-image https://.../manken.webp \
      --product-image https://.../urun.webp --no-magic-prompt \
      --width 1184 --height 1760 --seed 42

  # Ag yok: worker parser'inin uretecegi govdeyi yazdir:
  python test_request.py --model-image manken.png --product-image urun.png --dry-run

Vast anahtari: VAST_API_KEY env veya workspace .tmp/vast_key.txt.
SDK: pip install vastai-sdk (upstream pyworker istemcisiyle ayni desen).
"""
import argparse
import base64
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def image_ref(value: str) -> str:
    """Yerel dosya ise base64'e cevir; http(s) URL ise oldugu gibi birak."""
    if value.startswith(("http://", "https://")):
        return value
    p = Path(value)
    if not p.is_file():
        sys.exit(f"gorsel bulunamadi: {value}")
    return base64.b64encode(p.read_bytes()).decode()


def build_input(args) -> dict:
    inp = {
        "model_image": image_ref(args.model_image),
        "product_image": image_ref(args.product_image),
        "use_magic_prompt": not args.no_magic_prompt,
    }
    if args.prompt:
        inp["prompt"] = args.prompt
    if args.width or args.height:
        if not (args.width and args.height):
            sys.exit("--width ve --height birlikte verilmeli")
        inp["width"], inp["height"] = args.width, args.height
    if args.seed is not None:
        inp["seed"] = args.seed
    if getattr(args, "s3", False):
        # Worker /view teslimi guvenilmez (404 olabiliyor); S3 URL teslimi kullan.
        s3_env = {
            "S3_ACCESS_KEY_ID": "access_key_id",
            "S3_SECRET_ACCESS_KEY": "secret_access_key",
            "S3_ENDPOINT_URL": "endpoint_url",
            "S3_BUCKET_NAME": "bucket_name",
        }
        missing = [k for k in s3_env if not os.getenv(k)]
        if missing:
            sys.exit(f"--s3 icin eksik env: {', '.join(missing)}")
        inp["s3"] = {dst: os.environ[src] for src, dst in s3_env.items()}
        if os.getenv("S3_REGION"):
            inp["s3"]["region"] = os.environ["S3_REGION"]
    return inp


def find_outputs(obj):
    """Yanittan {filename, url} ciftlerini toplu ara (SDK bicimleri degisebilir)."""
    out = []
    if isinstance(obj, dict):
        if isinstance(obj.get("filename"), str) and obj.get("filename"):
            out.append({"filename": obj["filename"], "url": obj.get("url", "")})
        for v in obj.values():
            out.extend(find_outputs(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(find_outputs(v))
    return out


async def run(args):
    key_file = HERE.parent / ".tmp" / "vast_key.txt"
    if not os.getenv("VAST_API_KEY") and key_file.is_file():
        os.environ["VAST_API_KEY"] = key_file.read_text(encoding="utf-8").strip()

    import ssl

    import aiohttp
    from vastai import Serverless

    inp = build_input(args)
    payload = {"input": inp}
    print("endpoint:", args.endpoint)
    async with Serverless() as client:
        endpoint = await client.get_endpoint(name=args.endpoint)
        response = await endpoint.request("/generate/sync", payload, cost=100)

    print("yanit:", json.dumps(response, ensure_ascii=False)[:1200])
    outputs = find_outputs(response)
    if not outputs:
        sys.exit("HATA: yanitta cikti bulunamadi (yukaridaki govdeye bakin)")

    worker_url = response.get("url", "") if isinstance(response, dict) else ""
    item = outputs[0]
    out_path = Path(args.out or f"ideogram46_{item['filename']}")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # worker URL'leri self-signed sertifikali
    download_url = item["url"] or (
        worker_url.rstrip("/") + "/view?filename=" + item["filename"] + "&type=output"
        if worker_url else ""
    )
    if not download_url:
        sys.exit("HATA: cikti URL'i cozulemedi")
    async with aiohttp.ClientSession() as session:
        async with session.get(download_url, ssl=ctx) as resp:
            resp.raise_for_status()
            out_path.write_bytes(await resp.read())
    print(f"✓ kaydedildi: {out_path} ({out_path.stat().st_size} bayt)")


def main():
    ap = argparse.ArgumentParser(description="Ideogram 4.6 serverless test istemcisi")
    ap.add_argument("--endpoint", default="uts-ideogram46")
    ap.add_argument("--model-image", required=True, help="manken: yerel dosya veya http(s) URL")
    ap.add_argument("--product-image", required=True, help="urun: yerel dosya veya http(s) URL")
    ap.add_argument("--prompt", default=None, help="verilmezse worker varsayilani kullanilir")
    ap.add_argument("--no-magic-prompt", action="store_true")
    ap.add_argument("--width", type=int, default=None)
    ap.add_argument("--height", type=int, default=None)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--s3", action="store_true",
                    help="ciktiyi S3/Wasabi URL ile al (S3_* env gerekli; /view 404 olabilir)")
    ap.add_argument("--dry-run", action="store_true", help="ag yok; worker.govdesini yazdir")
    args = ap.parse_args()

    if args.dry_run:
        sys.path.insert(0, str(HERE))
        os.environ.setdefault("COMFYUI_INPUT_DIR", str(HERE / ".tmp-input"))
        import worker  # worker.py import-guvenli (SDK yoksa stub'larla yuklenir)

        body = worker.build_payload(build_input(args))
        print(json.dumps(body, indent=2, ensure_ascii=False)[:4000])
        return

    import asyncio

    asyncio.run(run(args))


if __name__ == "__main__":
    main()
