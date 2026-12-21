# JARVIS — Claude Code çalışma kuralları

Prosedür kaynağı `JARVIS_RUNBOOK.md`, mimari kaynağı `ARCHITECTURE.md` ve
`PROJECT_CONTEXT.md`'dir. Bu dosya yalnız sert kuralları, her biri tek satır
nedeniyle tutar; çelişkide runbook kazanır. Kurallar hook/deny ile de zorlanır.

## Başlarken

Konveyör lane'leri (istem `@jarvis lane=` ile başlar) yalnız ana checkout'taki
`build/conveyor/notes/lanes/<kind>.md`'yi (LANE_RULES.md'den üretilir) ve
istemini okur; runbook, durum,
roadmap ve `jarvis-*` skill'lerini yüklemez. Depo/git ve veri/şema kuralları
her yerde geçerlidir. Neden: kota ve çelişkisiz tek kaynak (Salih, 2026-10-12;
orkestratör denetimi, 2026-10-17).

Etkileşimli oturumlarda: işe başlamadan önce runbook → "Session bootstrap"
(kod erişimi dahil); dilimde `jarvis-slice`, kuyrukta `jarvis-queue` skill'i;
istem biçimi runbook → "Prompt template (lanes)".

## Sert kurallar

Depo ve git güvenliği:

- `uv.lock`'a dokunma; stage/commit etme. Neden: izlenmez, yerelde
  `.git/info/exclude` ile dışlıdır.
- `dev/dashboard/*` stage edilmez. Neden: dashboard emekli (yerine konveyor:
  `scripts/conveyor.py`, `build/conveyor/`; durum: pano artifact'ı), WIP'i
  stash'te.
- Stage'i yalnız açık yollarla yap. Neden: başka şeylerin yanlışlıkla commit'e
  girmesini önler.
- Açık yetki olmadan push yapma; yetki bir sonraki push'a taşınmaz. Neden:
  `main`'in push'u her seferinde Salih'in kararıdır. Lane `main`'i hiç push
  etmez; istisna yalnız `ci/*` dalları (runbook → "Push"). Tek `main` push yolu
  konveyor betiğinin iki anahtarlı kapısıdır (orkestratör onay dosyası +
  deterministik kontroller, runbook → "Konveyor"); karar Salih, 2026-10-09.
- Kuyruk çalışmalarında commit yalnız lane'in worktree dalına gider,
  canonical `main`'e değil. Neden: entegrasyonu orkestratör yapar.
- reset / restore / clean / stash ile iş silme veya saklama yok; silmeden önce
  hedefe bak. Neden: geri alınamaz, başka lane'in işi olabilir.
- Canlı connector / model / auth / ağ çağrısı ve paketli uygulamayı başlatma
  veya yeniden kurma yok (adım açıkça istemedikçe). Neden: maliyet ve yan etki.

Veri ve şema:

- Korunan yollar: `data\**`, `~\.jarvis\`, `.env*`, anahtar/sertifika/veritabanı
  dosyaları. Neden: operatör verisi ve sırlar.
- Testler `data\jarvis.db`'yi (canlı DB) açmaz. Neden: operatör verisini
  bozmamak; testler kendi izole TEMP'ini kullanır.
- `SCHEMA_VERSION` 10'da kalır (yalnız ek tablo, ALTER yok) schema-10
  sürümleri geri dönüş hedefi olduğu sürece. Neden: rollback eski şemayı
  okuyabilmeli.

Test ve bitiş (etkileşimli oturumlarda; lane'lerde LANE_RULES C3-C7):

- Testler `python -m unittest` ile koşar, `uv run` ile değil; etkileşimli
  oturumda `scripts/test.ps1`, lane'de `scripts/test_parallel.py`. Neden: UI
  testleri sistem Python'unda koşar; referans sonuç budur.
- Green means stop: gerekli test yeşilse commit et ve dur; fazladan test,
  denetim veya refactor ekleme. Neden: kabulden sonra iterasyon kapsamı şişirir.
- Gerekli tam suite yalnız tier gerektiriyorsa, dondurulmuş ağaçta bir kez.
  Neden: suite pahalıdır (runbook → "Testing discipline").
- Kural D: yalnız yük-duyarlı listedeki testler düşerse her biri tek başına bir kez yeniden koşulur (ayrıntı runbook → "Testing discipline"). Neden: makine boş değildir.
- Fail-closed: belirsizlik, daha yüksek risk tier'ı veya başka lane'in dosyası
  çıkarsa dur ve raporla. Neden: sessiz genişleme güvenlik ve çakışma riskidir.
- Commit öncesi `git diff --check`; amend yalnız aynı commit'i tamamlamak
  içindir ve raporun ikinci satırında `AMENDED: <neden>` olarak söylenir (ilk
  satır her zaman STATUS).

Lane ve worktree (etkileşimli oturumlarda; lane'lerde LANE_RULES C1/C2/C7;
ayrıntı runbook → "Session bootstrap"):

- Kod lane'i kendi worktree'sinde çalışır; ilk iş `git log -1` = istemdeki base
  SHA, uyuşmazlıkta dur. Neden: yanlış taban sessiz çakışma üretir.
- Entegre edilmeden worktree silinmez. Neden: entegrasyon yalnız Salih
  "entegre et" derse, orkestratör sırasıyla olur.
- Her lane yalnız sahip olduğu dosyalara dokunur. Neden: bir dosya aynı anda
  tek lane'indir.
- Son rapor çalışılan checkout'ta `build/reports/<slice-id>.md`'ye de yazılır.
  Neden: orkestratör raporu depodan okur.
