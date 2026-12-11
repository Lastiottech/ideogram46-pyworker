# Vast.ai Serverless — Ideogram 4.6 dev (ComfyUI) manken giydirme

E-ticaret iç çamaşırı kataloğu için çoklu referanslı görsel düzenleme servisi:
`image 1` = manken fotoğrafı, `image 2` = ürün fotoğrafı. Çıktı yalnızca
şirket içi katalog üretiminde kullanılır; servis dışarı açık genel API değildir.

## Mimari

```
istemci (test_request.py / UTS Go)
  │  POST run.vast.ai/route/  → worker URL
  ▼
/generate/sync  {"input": {"model_image": <URL|base64>, "product_image": ...,
                          "prompt"?, "use_magic_prompt"?, "width"?, "height"?, "seed"?}}
  │  worker.py request_parser (dostça alanlar → workflow_json)
  ▼
api-wrapper (127.0.0.1:18288) → ComfyUI (18188) → Ideogram4Scheduler → SaveImage
  ▼
yanıt: output[{filename,url}]  (S3 verilirse URL; yoksa worker /view)
```

Workflow (`workflow_ideogram46_edit.json`), Comfy-Org resmi Ideogram 4.6
image-edit şablonunun API biçimidir; ikinci referans (ürün) aynı sırayla hem
`Ideogram46MagicPrompt.images` hem `ReferenceMultiLatent.images` içine
bağlanır, snapback referansı yalnız mankendir.

## Dosyalar

| Dosya | Açıklama |
|---|---|
| `worker.py` | PyWorker kök worker'ı (upstream comfyui-json iskeleti + Ideogram parser + 2K benchmark). `start_server.sh` kökte `worker.py` bulunca bunu çalıştırır. |
| `workflow_ideogram46_edit.json` | API format workflow (aşağıdaki ayarlar gömülü). |
| `provisioning.sh` | Template `PROVISIONING_SCRIPT` gist'i: gated HF indirmeleri, benchmark workflow+görseli, sürüm kontrolü. Hive anahtarları **tanımlanmaz**. |
| `deploy_serverless.py` | Template + endpoint (0–5) + workergroup kurulumu. |
| `test_request.py` | Örnek istemci (`--dry-run` ağsız gövde üretir). |
| `start.sh` | Template `onstart` akışının dosyası (bilgi/yerel kullanım). |
| `requirements.txt` | `vastai-sdk>=0.3.0`, `nltk==3.10.0` (upstream ile aynı). |

## Workflow sabitleri (doğrulandı)

- `Ideogram4Scheduler`: `steps=12, mu=1.25, std=2.25, alpha=0.25` (4.6 profili; Ideogram 4 varsayılanı 20/0.0/1.75/0.5 değildir).
- Sampler `euler` (`KSamplerSelect` + `SamplerCustomAdvanced`); guider `BasicGuider` — model CFG-free çalıştığı için ayrı cfg alanı yoktur (KSampler'daki cfg=1.0 karşılığı).
- VAE `flux2-vae.safetensors`; metin kodlayıcı `qwen3vl_8b_int8_convrot.safetensors` (`CLIPLoader type=ideogram4`); Magic Prompt LoRA yalnız CLIP kolunda (`strength_model=0, strength_clip=1`), kodlama LoRA'sız clip ile yapılır.
- Çözünürlük: varsayılan manken fotoğrafının 32-gridine hizalanmış boyutu; istekte `width/height` verilirse her iki referans da o boyuta ölçeklenir (öneri: `1184x1760` veya `1024x1536`). 4K varsayılan değildir.
- Snapback (`change_threshold=15, blur=8, feather=60, shade_match=true`): değişmeyen pikseller mankenden geri yüklenir; boyut açıkça değiştirildiyse snapback devre dışı kalır (düğümün kendi davranışı).
- `use_magic_prompt=false` ise prompt aynen `CLIPTextEncode`'a gider.
- Varsayılan prompt, istekte `prompt` verilmezse: *"Dress the model from image 1 in the exact lingerie/underwear product from image 2..."* (worker.py `DEFAULT_PROMPT` + workflow düğümü 5).

## Modeller (gated, `HF_TOKEN` şart)

`ideogram-ai/Ideogram-4.6-dev-Comfy` reposundan tek-dosya build'ler:

| Dosya | Hedef klasör | Boyut |
|---|---|---|
| `diffusion_models/ideogram_4.6_int8_convrot.safetensors` | `models/diffusion_models/` | ~8.9 GB |
| `text_encoders/qwen3vl_8b_int8_convrot.safetensors` | `models/text_encoders/` | ~8.7 GB |
| `loras/qwen3vl_8b_ideogram_4.6_magic_prompt_lora_bf16.safetensors` | `models/loras/` | ~0.8 GB |
| `vae/flux2-vae.safetensors` (`Comfy-Org/flux2-dev`) | `models/vae/` | ~0.3 GB |

> **FP8 notu:** `-dev-Comfy` reposunda FP8 tek-dosya **yoktur**; ComfyUI'nin
> `UNETLoader` ile yüklediği build `int8_convrot`tur ve resmi Comfy rehberinin
> 24 GB kart varsayılanıdır. Diffusers biçimli `-dev-fp8` reposu (~21 GB set)
> ComfyUI'da yüklenemez. Toplam indirme ~19 GB.

## Ölçekleme (0–5 makine)

`deploy_serverless.py`:

- Endpoint: `min_load=0, cold_workers=0, max_workers=5, target_util=0.85,
  target_queue_time=15, max_queue_time=20, inactivity_timeout=300`.
  Bekleyen istek gelince 0→1; kuyruk süresi eşiği aşarsa 5'e kadar açılır;
  5 dk boş kalınca 0'a düşer.
- Worker: `allow_parallel_requests=False` (ComfyUI tek iş), benchmark
  `runs=3, concurrency=1` 1024×1536 edit işiyle.
- Donanım: `gpu_ram>=24` (GB birimi!), `compute_cap>=890` (Ada/Blackwell;
  RTX 3090 elenir), disk ≥80 GB. RTX 4090/5090 öncelikli; L40S/RTX 6000 Ada alternatif.

## Kurulum

```bash
# 1) Bu klasörü pyworker fork repo olarak yayınla (start_server.sh klonlar):
#    https://github.com/Lastiottech/ideogram46-pyworker (worker.py kökte)

# 2) Ön izleme:
HF_TOKEN=hf_... python deploy_serverless.py --dry-run

# 3) Gerçek kurulum (gist + template + endpoint + workergroup):
HF_TOKEN=hf_... python deploy_serverless.py
# Vast anahtarı VAST_API_KEY env veya ../../.tmp/vast_key.txt

# 4) Test (ilk istek model indirir; 30 sn–2 dk cold start normaldir):
python test_request.py --model-image manken.png --product-image urun.png --out ornek.png
```

İlk istek öncesi golden test: sabit manken+ürün, sabit seed ile çalıştırın;
sonucu UTS tarafında mevcut Qwen üretimiyle yan yana karşılaştırın.

## Bilinen tuzaklar (bu kurulumda korundu)

- `gpu_ram`: workergroup `search_params` **GB**, template `extra_filters` **MB**.
- Template API'de DELETE yok; her edit yeni ID/hash üretir — workergroup'u yeni hash'e bağlayın.
- Provisioning gist'i silinirse template ölür; gist URL canlı kalmalı.
- `BENCHMARK_JSON_PATH` olmadan worker SD1.5 fallback'ine düşer ve asla ready olmaz; provisioning `/workspace/ideogram_benchmark.json` yazar, worker'da tier-2 fallback de vardır.
- Provisioning değişikliği rolling update ile işlemez; instance destroy gerekir.
- Referanslar gizlice düşmemesi için `ReferenceMultiLatent`'e VAE bağlıdır ve autogrow alanları düz anahtarlıdır (`images.image1`, `images.image0`...).
- HF token template env'dedir (özel template); dağıtmayın, sızarsa döndürün.
- Bakiye/2. endpoint limiti: endpoint oluşturma başarısız olursa konsol bakiyesini kontrol edin.

## Kaynaklar

- https://docs.comfy.org/tutorials/image/ideogram/ideogram-4-6
- https://github.com/Comfy-Org/workflow_templates (resmi edit şablonu)
- https://github.com/vast-ai/pyworker (`workers/comfyui-json`)
- https://huggingface.co/ideogram-ai/Ideogram-4.6-dev-Comfy
