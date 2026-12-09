# SMOKE1 — Salih için 10 adımlık el denemesi

Bu liste bugünkü `main`'in yaptığını anlatır. Sırayla git. Her adımda bir
"Beklenen" ve bir "Olmazsa" satırı var. Olmazsa: düzeltmeye çalışma, ekran
görüntüsünü ve konsoldaki son satırı ESKİ/ÖN'e gönder.

Komutlar `C:\dev\JARVIS` klasöründe, PowerShell'de çalışır. Hiçbiri veri
silmez, ayar dosyası yazmaz, push etmez.

"henüz yok" yazan adım bugün çalışmaz. Listede durur, getirecek dilim yanında
yazılı.

## 1. Pencere açılır

- Makine: Predator
- Yap: Önce servis: `python -m jarvis.face.service_host`. Konsolda `running`
  yazınca ikinci bir PowerShell'de pencere: `python -m jarvis.face.shell`
- Beklenen: Servis konsolunda `running`, ekranda JARVIS penceresi (halka /
  okuma görünümü).
- Olmazsa: Servis konsolundaki `start_failure: ...` satırını ya da pencere
  konsolundaki `JARVIS zaten açık.` satırını, pencerenin ekran görüntüsüyle
  ESKİ/ÖN'e gönder.

<!-- kanıt: jarvis/face/service_host.py:476 (prog), :486 start_failure, :488 running; jarvis/face/shell.py:2-5, :208 main, :245 connect.choose, :248-250 BUSY, :321-322 __main__ -->

## 2. Yaz -> cevap gelir

- Makine: Predator
- Yap: Alttaki kutuya ("JARVIS'e yaz ya da Konuş'a tıkla") kısa bir soru yaz,
  Gönder'e bas.
- Beklenen: Mesajın sohbette görünür, ardından JARVIS'in cevabı yeni bir satır
  olarak gelir (pencere halkadaysa "Cevap hazır" şeridi çıkar).
- Olmazsa: Cevap yerine sistem satırı geldiyse o satırın ekran görüntüsünü ve
  servis konsolunun son satırlarını ESKİ/ÖN'e gönder (beyin kapalıysa her tur
  sistem satırıyla biter).

<!-- kanıt: jarvis/face/qml/Composer.qml:343 placeholder; jarvis/face/qml/SendButton.qml:24 "Gönder"; jarvis/face/view.py:901-913 send; jarvis/face/service_host.py:61-66 make_brain (brain_live); jarvis/face/qml/AnswerStrip.qml:1 -->

## 3. İkinci mesaj "sırada" görünür

- Makine: Predator
- Yap: Cevap gelmeden ikinci bir mesaj yazıp Gönder'e bas.
- Beklenen: henüz yok — pencerede "sırada" göstergesi bugün yok. Bugün halka
  "düşünüyor" durumunda kalır, ikinci mesaj ilk cevap bitince gönderilebilir.
  Getirecek dilim: atanmadı (ÖN belirler).
- Olmazsa: İkinci mesaj kaybolduysa ya da ilk cevap hiç gelmediyse iki ekran
  görüntüsünü (gönderirken / sonra) ESKİ/ÖN'e gönder.

<!-- kanıt: jarvis/face/local_service.py:944 ring "thinking" while busy; jarvis/face/composer.py:146 text frozen while busy; sırada göstergesi jarvis/face altında yok (yalnız eski UI: jarvis/ui/i18n/jarvis_tr-TR.ts:2067) -->

## 4. Telegram'dan yaz -> cevap telefona gelir

- Makine: Telefon (Predator'da servis açık)
- Yap: Telefondan JARVIS botuna kısa bir mesaj yaz.
- Beklenen: Mesaj Predator penceresinde görünür, cevap telefona gelir.
  Ön koşul: servis ayarında Telegram açık (`telegram_live`); ÖN kurar.
- Olmazsa: Telefon ekranının görüntüsünü ve servis konsolunun son satırlarını
  ESKİ/ÖN'e gönder.

<!-- kanıt: jarvis/face/service_host.py:8 (Telegram only when telegram_live), :239, :327; jarvis/face/service_config.py:38, :57; jarvis/talk_tg_in.py:86 TgInbox; jarvis/talk_tg_out.py:257 step -->

## 5. Nitro'dan bağlan

- Makine: Nitro (Predator'da servis açık, Tailscale ikisinde de açık)
- Yap: Nitro'da `python -m jarvis.face.shell`. "Bu bilgisayarı eşleştir"
  ekranına Predator'ın Tailscale adresini (100. ile başlar) ve 8 haneli kodu
  yaz, Eşleştir'e bas.
- Beklenen: "Eşleşti", ardından Predator'daki sohbet Nitro penceresinde
  görünür. Not: Predator'da kodu veren "Cihaz eşleştir" menüsü henüz yok;
  getirecek dilim: atanmadı (ÖN belirler). Servis ayarında uzak adres
  (`net.remote_bind`) boşsa uzak bağlantı kapalıdır; ÖN kurar.
- Olmazsa: Nitro'daki hata satırının ("Kod yanlış ya da süresi dolmuş..." ya
  da "Predator'a ulaşılamıyor. Tailscale açık mı?") ekran görüntüsünü ve
  Predator'da `python -m jarvis.face.devices --root C:\dev\JARVIS list`
  çıktısını (yalnız okur) ESKİ/ÖN'e gönder.

<!-- kanıt: jarvis/face/qml/PairScreen.qml:119, :132; jarvis/face/pair_form.py:58-60, :99-101; jarvis/face/connect.py:92-126 choose; jarvis/face/service_config.py:5, :118 remote_bind; jarvis/face/service_host.py:199-201; jarvis/face/view.py:725 pairCodeRequest (QML çağıranı yok); jarvis/face/devices.py:315-330 list -->

## 6. Sesli oku

- Makine: Predator
- Yap: Sesli modda bir cevabın altındaki "Sesli oku"ya bas.
- Beklenen: Cevap sesli okunur; Kalanlar'da "Sesli okuma" işi görünür.
- Olmazsa: Düğme hiç yoksa ya da ses gelmezse ekran görüntüsünü ve pencere
  konsolundaki `QtMultimedia yok: dikte kapalı, yazı çalışır` satırını (varsa)
  ESKİ/ÖN'e gönder.

<!-- kanıt: jarvis/face/qml/JarvisTurn.qml:123-126 "Sesli oku" (sesli mod); jarvis/face/qml/AnswerStrip.qml:57-62; jarvis/face/view.py:1216-1217 speakEntry, :1287 readAloudAvailable; jarvis/talk_tts.py:296 "Sesli okuma"; jarvis/face/shell.py:272 -->

## 7. Eki görüntüle

- Makine: Predator
- Yap: Bir dosya ekleyip gönder; sohbetteki ek çipine bak.
- Beklenen: henüz yok — eki pencerede açıp görüntüleme bugün yok. Bugün çip
  yalnız adı ve boyutu gösterir; "Telefona gönder" çalışır. Getirecek dilim:
  atanmadı (ÖN belirler).
- Olmazsa: Çip hiç çıkmadıysa ekran görüntüsünü ESKİ/ÖN'e gönder.

<!-- kanıt: jarvis/face/qml/AttachChip.qml:46 ad, :56 boyut, :97-98 telefon durumları; jarvis/face/port.py:153-154 detach / attachment_to_phone; görüntüleme etiketi jarvis/face altında yok -->

## 8. Dora benzeri metin -> "Dora verisi gibi görünüyor, beyne gönderilmedi"

- Makine: Predator
- Yap: Dora verisine benzeyen bir deneme metni yaz, Gönder'e bas.
- Beklenen: Sohbette tek bir sistem satırı: "Dora verisi gibi görünüyor, beyne
  gönderilmedi". Yazdığın metin sohbette kalmaz.
  Ön koşul: servis ayarında beyin açık (`brain_live`); ÖN kurar.
- Olmazsa: Metin sohbette göründüyse ya da cevap geldiyse ekran görüntüsünü
  hemen ESKİ/ÖN'e gönder (metni kopyalayıp başka yere yapıştırma).

<!-- kanıt: jarvis/face/service_host.py:66 make_brain (brain_live); jarvis/face/local_service.py:235 screen (BrainPort only), :222 DORA_NOTE, :241-253 gate, :310-311 system row, :1072-1081 _gate -->

## 9. Kalanlar

- Makine: Predator
- Yap: Sağ paneldeki "Kalanlar" sekmesini aç.
- Beklenen: Kalanlar listesi ve süren işler görünür. "Kalanlara ekle" /
  "Öneriler" düğmesi henüz yok — getirecek dilim: REMAININGADD1.
- Olmazsa: Sekme boş ya da hatalıysa ekran görüntüsünü ESKİ/ÖN'e gönder.

<!-- kanıt: jarvis/face/qml/RightPane.qml:54, :182; jarvis/face/qml/RemainingTab.qml:13; jarvis/talk_remaining.py:1; "Kalanlara ekle"/"Öneriler" jarvis/face altında yok -->

## 10. İş durdur

- Makine: Predator
- Yap: Süren bir iş varken (ör. adım 6'daki "Sesli okuma") Kalanlar'da o işin
  satırındaki "Durdur"a bas.
- Beklenen: İş durur; satır "sürüyor" durumundan çıkar.
- Olmazsa: Satır "durdurulamadı" kaldıysa ekran görüntüsünü ve servis
  konsolunun son satırlarını ESKİ/ÖN'e gönder.

<!-- kanıt: jarvis/face/qml/RemainingTab.qml:313, :324, :341 "Durdur"; jarvis/face/view.py:557-558 stopJob; jarvis/face/port.py:155 stop_job; jarvis/face/local_service.py:1048 -->

Not: Yerel pencerede (servis kapalıyken) "Konuş" düğmesi görünmez; yazı
çalışır. Getirecek dilim: DICTAVAIL1.

<!-- kanıt: jarvis/face/shell.py:283-284 has_upload; jarvis/face/qml/TalkButton.qml:44 -->
