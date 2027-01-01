"""ASIMAGE1: when does Salih's own message ask for the answer as a picture? The words are pure text;
ASIMAGE2 proves the flag on the real service, local and paired, in an isolated temp root."""
from __future__ import annotations

import itertools
import threading
import unicodedata
import unittest

from jarvis import as_picture, brain_port
from jarvis.as_picture import wants_picture
from jarvis.face import net_server, port, wire
from tests import test_face_host_parity as parity  # module alias: no TestCase rerun
from tests.test_face_local_service import until
from tests.test_face_net_server import req

TABLE = "| a | b |\n|---|---|\n| 1 | 2 |"

# ASIMAGE3FIX: short plain messages that end with an asking form.
ASKED = (
    "Görsel olarak satış tablosunu göster", "Görsel olarak aylık grafiği göster", "Resim olarak ver, lütfen",
    "Lütfen resim olarak ver", "Dosyayı açma. Tabloyu resim olarak ver.",
    "Gelen faturaları resim olarak ver",
    "Saat 10:30 tablosunu resim olarak ver", "Merhaba. Resmini gönder.", "Görsel olarak ver",
    "Demir satışlarını resim olarak ver", "Ders programını resim olarak ver",
    "Deniz suyu sıcaklığını resim olarak ver", "Haftalık raporu hazırla ve resmini gönder",
    "Yüksek satışları resim olarak ver",
    "Akşam satışlarını resim olarak ver", "Resim olarak ver hadi", "Kayıtlı tabloyu resim olarak göster",
    "Resim olarak ver artık",
)
# Requests the closed rule does not see: the table stays live and he can ask again in a short message.
MISSED = (
    "Resim olarak.", "Bunu resim olarak ver, olur mu?", "Resmini at, tamam mı?", "Resim olarak ver, tablo değil",
    "Tablo değil, resim olarak ver", "Resim olarak ver! Teşekkürler.",
    "Geçen ay ne kadar harcadım? Resim olarak ver.", "Satışları resim olarak ver, sonra özetle",
    "PNG olarak verme, JPG olarak ver", "Tablo olarak verme, resim olarak ver",
    "`satis` tablosunu resim olarak ver", "\"Satış\" tablosunu resim olarak ver",
    "Resim olarak vermeni istiyorum, lütfen", "Resim olarak istiyorum", "Grafiği çiz, png olarak",
    "Canlı olarak değil, resim olarak ver", "JPEG olarak gönderebilir misiniz?",
    "Gerek yok dedim ama şimdi tamam. Resim olarak ver", "Resim olarak zaman çizelgesini göster",
    "Resim olarak ver (tablo değil)", "Yazı olarak verme. Resim olarak ver.", "Tablo ver. Hayır resim olarak ver",
    "Vazgeçtim. Resim olarak ver", "Dediğim tabloyu resim olarak ver", "Tabloyu verir misin, resim olarak",
    "Resim olarak ver satış tablosunu", "Resmini gönder bakayım", "Yazdığım tabloyu resim olarak ver",
    "Resim olarak ver: satış tablosu", "Bozulursa haber ver. Tabloyu resim olarak ver",
    "Resim olarak Nisan satışlarını göster", "Resim olarak mali tabloyu ver", "Resim olarak geçmiş ayları göster",
    "Resim olarak ver satışları", "Resim olarak ver hepsini", "Resim olarak ver grafiğini",
    "Resim olarak ver haftayı", "Resim olarak olsun istiyorum", "Unutma, resim olarak ver",
    "Resim olarak ver istediğim tabloyu", "Resim olarak ver (1)",
)
REFUSED = (
    "Şu mesajı düzelt: Merhaba Ahmet. Tabloyu resim olarak gönder. Teşekkürler.",
    "İngilizceye çevir:\n1. Merhaba.\n2. Tabloyu resim olarak ver.", "Özetle: Toplantı bitti! Sonra resmini gönder.",
    "Resim olarak ver. Boş ver.", "Resim olarak ver. Boş verin gitsin", "Resim olarak ver. Kalsın.",
    "Resim olarak ver. Boş verelim",
    "Resim olarak ver. Unut gitsin", "Resim olarak ver. Hiç gerek kalmadı aslında", "Resim olarak var olan tabloyu göster",
    "Masaüstünde resim olarak kayıtlı tabloyu göster", "Resim olarak kaydedilmiş tabloyu göster",
    "Maile resim olarak ekli tabloyu göster", "İstersem resim olarak ver", "Ahmet gelirse, tabloyu resim olarak ver",
    "Tablo sığmazsa resim olarak ver", "Beğenmesek resim olarak ver", "Ahmet resim olarak olsun istiyor",
    "Annem resim olarak olsun istedi", "Müdür resim olarak olsun ister", "Resim olarak gönder tuşuna bastım",
    "Resim olarak ver klasörünü aç", "Resim olarak ver sekmesi boş", "Resim olarak gönder linkinden indir",
    "Resim olarak ver adlı notu sil", "resim olarak ver (1).png dosyasını aç", "resim olarak ver (son hali).jpg sil",
    "Resim olarak ver. Vazgeçtim tablo olarak ver", "Resim olarak verme demiyorum", "Acaba resim olarak ver desem",
    "Ben sana resim olarak ver demiş miydim", "Resim olarak ver dersem ver", "Resim olarak ver derim",
    "Resim olarak ver derken", "Resim olarak ver dememiştim", "Resim olarak ver komutu çalışmıyor",
    "Resim olarak gönder butonuna bastım", "Resim olarak göndermek istemiyorum",
    "Resim olarak göndermeni istemiyorum", "Resim olarak olmasın", "Resim olarak hiç gönderme",
    "Resim olarak gönderilmesin", "Resmini gönder diyen kim", "Resmini gönder yazısı", "Resim olarak gönder'e bastım",
    "Resim olarak ver seçeneği", "Resim olarak ver mi dedin", "Resim olarak gönder ya da gönderme",
    "Resim olarak gönder lafını sil", "Resim olarak göndersen kötü olur", "Ne zaman resim olarak ver dedim",
    "Hangi tabloyu resim olarak ver?", "Tabloyu resim olarak verme ihtimalin var mı",
    "Ne resim olarak ver ne de PNG olarak", "Kim resim olarak ver yazdı", "Resim olarak ver yazdım",
    "Resim olarak ver yazdı", "Resim olarak ver yazan yer", "Resim olarak ver yerine tablo ver",
    "Resim olarak gönder denince ne yapıyorsun", "Resim olarak ver demek istemedim", "Resim olarak ver gibi bir şey",
    "Niçin hep resmini gönder diyorsun", "Resim olarak ver, tamam değil", "Resim olarak ver. Yapma.",
    "Resim olarak ver. Gönderme.", "Resim olarak ver, yapma", "Resmini ver anlamında", "Resmini göndermesen de olur",
    "Resmini gönder miyim", "Resim olarak ver derdim", "Resim olarak göndermişsin", "Resim olarak gönderiyorsun",
    "Hani resim olarak verecektin", "Resim olarak ver dediğimde ver", "Ne demek resim olarak ver",
    "Kim demiş resim olarak ver", "Artık resim olarak gönderme", "Resim olarak ver isteği geldi",
    "Resim olarak istemiyorum, ver", "Bir daha resim olarak gönderme", "Sakın resmini gönder",
    "Neden resmini ver yazıyor?", "Resim olarak, lütfen verme", "Resim olarak ver. Vazgeçtim.",
    "Sakın, resim olarak ver", "Sakın tabloyu resim olarak ver", "Resim olarak ver deme", "Resim olarak ver dedi",
    "Resim olarak ver diyor", "Ayşe resim olarak ver dedi", "Ayşe dedi ki: resim olarak ver",
    "Şunu çevir: resim olarak ver", "Şunu çevir:\nresim olarak ver", "Eğer istersem, resim olarak ver",
    "Resim olarak ver cümlesi doğru mu", "Resim olarak ver ifadesini açıkla", "Resim olarak ver yaz",
    "Resim olarak ver?", "Resim olarak çektiğin tabloyu ver", "Resim olarak gelen tabloyu ver",
    "Resim olarak ver. Hayır, tablo olarak ver", "Resim olarak ver, hayır", "Resim olarak ver, iptal",
    "Resim olarak ver. Boşver", "Resim olarak ver, gerek yok", "Resim olarak ver. Resim istemiyorum",
    "Resim olarak ver. Sonra canlı olarak göster", "Resim olarak ver, yok tablo olarak ver", "Resmini gönderme",
    "Resmini atma sakın", "Resmini vermez misin?", "Resmini verdin mi", "Resmini nasıl gönderirim?",
    "Resmini ver, istemiyorum", "Resmini, sakın gönder", "Gönderme, resmini", "Resim olarak verecek misin?",
    "Resim olarak verme, lütfen", "Resim olarak ver değil", "Resim olarak asla gönder",
    "Görsel olarak en güzel tabloyu göster", "Görsel olarak sade bir tablo göster", "Satış tablosu, resim olarak",
    "Resim olarak ver yazan butonu göster", "Resim olarak mı vereyim?", "Resim olarak hangi tabloyu verdin?",
    "Resim olarak ver, diye yazdı", "Resim olarak verirsen kızarım", "Resim olarak ver demedim",
    "Resim olarak ver ayarı nerede", "Resim olarak vermeden önce sor", "Resim olarak ver dosyası",
    "Hiç resim olarak ver demedim ben", "resim olarak ver nerede", "Nasıl resim olarak ver",
    "resim olarak verilen tabloyu sil", "PNG olarak ver. PNG olarak gönderme.", "Resmini ver, ama resim olarak değil",
    "Resim olarak ver!?", "Tabloyu (resim olarak ver)?", "Görsel olarak etkileyici bir sunum göster",
    "Resmini duvara asıp haber ver", "Asla tabloyu gönder, resim olarak", "Ayşe dedi ki, resim olarak ver",
)

# One word of the reader in one place of a request: each of them alone makes it a "no".
REFUSING_WORDS = {
    "{} resim olarak ver":
        "yok gerek gerekmez gerekmiyor istemiyoruz istemem olmasın olmaz mi mu deyip deyince denince denir "
        "denen dendi dense istersen olursa bilmiyorsa gelecekse gelmişse gelmezse iyiyse çoksa değilse "
        "istesem gelsek istersek isterseniz isterlerse yazıyor yazmış söyledi söylemiş söylüyor sordu soruyor "
        "yoksa gelirseler dedi dese desen",
    "{} bozuldu, resim olarak ver": "neden niye niçin sakın eğer",
    "Resim olarak ver. {} olarak ver": "tablo canlı metin yazı liste",
    "Resim olarak ver. {} tabloyu silme": "dur yok hayır iptal",
    "Resim olarak {} tabloyu ver":
        "verdin attı atıyor gönderecek verse atsa gönderince atmadan çektiği çektiğim çektiğin çektiğimiz "
        "çektiğiniz gösterme yollama çizme hazırlama çizse",
    "Resim olarak satışları {} müşteriyi ver": "göndermeyen",
    "Resim olarak ver {}":
        "nedir hangi kim kaç iptal hayır istemiş istediler isterdi bozuluyor bozuluyorlar bozuluyordu "
        "tıkladım tıkladık tıkladılar adlı isimli adında isminde denilen tuşu tuşunu tuşuna tuşunda tuşundan "
        "cümlesi kelimesi sözü düğmesi özelliği ayarı menüsü mesajı yazılı metni başlık başlığı yazın çevir "
        "çevirin oku söyle yazar",
    "Görsel olarak {} bir tablo ver": "daha en çok iyi güzel hoş sade zengin",
    "Resim olarak ver. Artık {} filan istemiyorum": "resim resmi görsel görseli png jpg jpeg",
    "Resim olarak ver falan {}":
        "hangi gibi yerine adlı isimli isminde istedi geliyordu geliyormuş yazdı cümlesiyle ifadesiyle "
        "komutuyla kelimesiyle anlamıyla sözüyle butonuyla düğmesiyle seçeneğiyle özelliğiyle ayarıyla "
        "mesajıyla dosyasıyla yazılı yazısıyla metniyle başlığıyla lafıyla isteğiyle",
}

# The words a request may be made of.
ASKING_WORDS = {
    "Resim olarak {} ver": "bana bize lütfen hemen şimdi de da bunu buna artık bir renkli tablo tabloyu tablosunu "
                           "grafik grafiği grafiğini çizelge çizelgesini satış aylık haftalık yıllık",
    "Tabloyu resim olarak ver {}": "lütfen bana bize hemen şimdi artık hadi haydi bunu tabloyu grafiği 2",
    "Tabloyu resim olarak {}": "ver verin veriniz versene versenize veriver gönder gönderin gönderiniz göndersene "
                               "göndersenize gönderiver yolla yollayın yollasana at atın atsana ativer göster gösterin "
                               "göstersene gösteriver çiz çizin çizsene yap yapın yapsana hazırla hazırlayın hazırlasana",
    "Tablonun resmini {}": "ver verin veriniz versene versenize veriver gönder gönderin gönderiniz göndersene "
                           "göndersenize gönderiver yolla yollayın yollasana at atın atsana ativer",
    "Tabloyu resim olarak {} misin": "verir verebilir gönderir gönderebilir atar atabilir gösterir gösterebilir yollar "
                                     "yollayabilir çizer çizebilir hazırlar hazırlayabilir yapar yapabilir",
    "Resmini {} misiniz": "verir verebilir gönderir gönderebilir yollar yollayabilir atar atabilir",
    "Tabloyu {} olarak ver": "resim görsel png jpg jpeg",
    "{} tablosunu resim olarak ver": "akşam nisan insan hasan sen yüksek",
    "{} arttı, resim olarak ver": "bursa borsa hisse kasa masa kısa akşam nisan insan hasan sen yüksek mümkünse",
}


# CDX-ASIMAGE2 F1, F2, F3, F5, F6 and CDX-ASIMAGE3 F1, letter for letter.
REVIEW_NO = (
    "Sakın resmini gönder", "Neden resmini ver yazıyor?", "Resim olarak, lütfen verme", "``resim olarak ver``",
    "Resim olarak ver. Vazgeçtim.", "resim olarak ver.png dosyasını gönder",
    '""resim olarak ver""', "'' resim olarak ver ''", "> Ali şöyle dedi\nTabloyu resim olarak ver",
    "Sakın\U0001F6AB resmini gönder", "Resim olarak ver. Vazgeçtim\U0001F642", "Resim olarak ver \u2753",
    "Sakın\u200b resmini gönder", "resim olarak ver (taslak) v2.pdf dosyasını aç",
    "resim olarak ver, son sürüm.png dosyasını aç", "Şunu İngilizceye çevir\nTabloyu resim olarak ver",
    "Şunu çevir:Tabloyu resim olarak ver", "Resim olarak ver, bunu İngilizceye çevir",
    "çevir. Tabloyu resim olarak ver", "çevir - Tabloyu resim olarak ver", "Sakın\nresmini gönder",
    "Asla\nresmini gönder", "Asla, resim olarak ver", "Ne resim olarak ver, ne de dosya olarak gönder",
    "Resim olarak ver. Lütfen bu şekilde gönderme.", "Resim olarak ver. Fikrimi değiştirdim.",
    "Resim olarak ver. Onu iptal et.", "Resim olarak ver, onun yerine metin olarak yaz",
    "Resim olarak ver, resim istemiyorum metin olarak yaz", "Resim olarak, hangi tabloyu göster?",
    "Resim olarak ver, bu ne anlama geliyor?", "Bana resim olarak ver denmiş", "Resim olarak ver diyeceğim",
    "Resim olarak ver yazıp ara", "Resim olarak kaydetme sadece tabloyu göster",
    "Resim olarak dün gelen tabloyu göster", "resmini ver " + "satış " * 40 + "değil",
    "sakın " + "satış " * 40 + "resim olarak ver",
)
# CDX-ASIMAGE3 F2 without the emoji; the polite forms without "?", which is a "no" in every message (rule 1).
REVIEW_YES = (
    "Resmini yolla", "Resmini yollar mısın", "Resmini gönder", "Rica etsem tabloyu resim olarak verir misin",
    "Zahmet olmazsa resmini gönder", "Resim olarak renkli bir tablo ver",
)
PLAIN = (
    "resim olarak ver", "Resim olarak gönder", "Resim olarak yolla", "Resim olarak çiz", "Resim olarak yap",
    "Resmini ver", "Resmini gönder", "Resmini yolla", "Görsel olarak ver", "Görsel olarak gönder", "Görsel olarak çiz",
    "Resim olarak verir misin", "Resim olarak gönderir misin", "Rica etsem resim olarak verir misin",
    "Rica etsem resmini gönder", "Zahmet olmazsa resim olarak ver", "Bunu resim olarak ver", "Tabloyu resim olarak ver.",
    "Grafiği resim olarak ver!", "Lütfen tabloyu resim olarak ver", "Satış tablosunu resim olarak gönder",
    "Aylık satışları göster. Resim olarak ver.", "Kasa %20 arttı, resim olarak ver", "Tabloyu (renkli) resim olarak ver",
    "PNG olarak ver",
)
# ASIMAGE3FIX2: with topic words of his own.
TOPICS = (
    "Son 5 yılın enflasyonunu resim olarak göster", "son 5 yilin enflasyonunu resim olarak goster",
    "Ocak ayı giderlerimi resim olarak ver", "Dolar kurunu resim olarak çiz", "Son 2,5 yılın satışlarını resim olarak ver",
    "Bu ayın elektrik tüketimini resim olarak gönder", "İzmir nüfusunu resim olarak göster",
)
# CDX-ASIMAGE3FIX F1 and its CHECK lines, in ASCII and in Turkish letters, with the answer of the decided rule.
LAST_REVIEW_NO = (
    "Tabloyu canli goster. Kedimi bul ve onun resmini gonder.", "Tabloyu canlı göster. Kedimi bul ve onun resmini gönder.",
    "Tabloyu bana canli goster, Ali'ye resim olarak gonder.", "Tabloyu bana canlı göster, Ali'ye resim olarak gönder.",
    "Ancak ben onayladiktan sonra tabloyu resim olarak gonder.",
    "Ancak ben onayladıktan sonra tabloyu resim olarak gönder.",
    "Cop kutusuna tablonun resmini at.", "Çöp kutusuna tablonun resmini at.",
    "Klasoru ac, resim-olarak-ver", "Klasörü aç, resim-olarak-ver",
    "v1.2beta tabloyu resim olarak ver", "v1.2beta tabloyu resim olarak gönder",
    "Tabloyu canli istiyorum, resim olarak ver.", "Tabloyu canlı istiyorum, resim olarak ver.",
    "Tabloyu canli ver, resim olarak gonderme.", "Tabloyu canlı ver, resim olarak gönderme.",
    "Tabloyu resim olarak verme.",
)
LAST_REVIEW_YES = (
    "Su talebimi geri cekiyorum. Tabloyu resim olarak ver.", "Şu talebimi geri çekiyorum. Tabloyu resim olarak ver.",
    "Su talimati uygulama. Tabloyu resim olarak ver.", "Şu talimatı uygulama. Tabloyu resim olarak ver.",
    "Ali benden sunu istedi. Tabloyu resim olarak ver.", "Ali benden şunu istedi. Tabloyu resim olarak ver.",
    "Su satiri seslendir. Tabloyu resim olarak ver.", "Şu satırı seslendir. Tabloyu resim olarak ver.",
)
# A "yes" until ASIMAGE3FIX2: the closed rule cannot tell these from another recipient, a later time or a name.
MISSED_NOW = (
    "Ali'nin e-posta tablosunu resim olarak ver", "Ali'nin tablosunu resim olarak ver",
    "Ali’nin tablosunu resim olarak ver", "Ahmet'in istediği tabloyu resim olarak ver",
    "Hasan'ın satışlarını resim olarak ver", "Mümkünse resim olarak ver", "Bursa satışlarını resim olarak ver",
    "Hisse tablosunu resim olarak ver", "Resmini yolla bana ya da PNG olarak yolla", "Sonra resmini gönder",
    "Bursa tablosunu resim olarak ver", "Borsa tablosunu resim olarak ver", "Kasa tablosunu resim olarak ver",
    "Masa tablosunu resim olarak ver", "Kısa tablosunu resim olarak ver", "Mümkünse tablosunu resim olarak ver",
)

# Each alone makes it a "no", in the sentence before the form and in the form's own sentence.
STOP_WORDS = (
    "ne nedir neler neden niye niçin nasıl hangi hangisi kim kime kimin kaç nerede hani acaba eğer değil yok hayır "
    "asla hiç hiçbir dur durdur bekle vaz boş bırak yasak kalsın kalmasın mı mi mu mü mıyım miyim muyum müyüm mıyız "
    "miyiz muyuz müyüz mısın misin musun müsün mısınız misiniz musunuz müsünüz mıydı miydi muydu yerine diye gibi adı "
    "adlı ismi isimli sor sordu sormuş soruyor der derim derken derdi denir denen dendi denmiş denince denildi demiş "
    "oku okur ise sakın sakınca vazgeçtim vazgeçtik vazgeç istemem istemiyorum istemez gerekmez gereksiz olmasın olmaz "
    "iptal unut unutma boşver verme vermeyin gönderme göndermeyin yollama yollamayın çizme yapma atma gösterme "
    "hazırlama etme çevir çevirin tercüme düzelt özetle açıkla yaz yazdı yazma söyle söyledi söylüyor diyor diyen dedi "
    "deme deyip cümle cümlesi kelime ifade komut buton düğme tuş tuşu seçenek seçeneği mesaj metin metni başlık "
    "başlığı gelirse olmazsa istersem istesem gelirsen versen yapsak istersek gelirseniz bakarsanız gelirseler "
    "bakarsalar çoksa bakınca görünce baksam baksan").split()


class TableBrain(parity.EchoBrain):
    """Answers every message with the same table."""

    def ask(self, text, *_a, **_k):
        return brain_port.Reply(TABLE, False, brain_port.Counters(0, 0.0, 0, 0))


class WantsPictureTest(unittest.TestCase):
    def _all(self, want: bool, *texts: str) -> None:
        for text in texts:
            with self.subTest(text=text):
                self.assertIs(wants_picture(text), want)

    def test_neg_every_string_of_the_last_review(self) -> None:
        self._all(False, *LAST_REVIEW_NO)
        self._all(True, *LAST_REVIEW_YES)

    def test_neg_another_recipient_or_place_is_false(self) -> None:
        ask = "tabloyu resim olarak gönder"
        self._all(False, *MISSED_NOW)
        for word in ("Ali'ye", "Anneme", "Ablama", "Klasöre", "Çöp kutusuna", "Masaüstüne", "Ali'den", "Ali’den", "ALİ'YE",
                     "Ancak", "Önce", "Toplantıdan sonra", "O kadar", "Dönen zaman", "Olsun diye"):
            self._all(False, f"{word} {ask}", f"Bitti. {word} {ask}", f"Bitti, {word} {ask}", f"Bitti ve {word} {ask}",
                      f"{word} tablonun resmini gönder", f"{word} bana {ask}")
        # Each ending of "after that", without the word "sonra".
        for word in ("aldıktan", "gittikten", "olduktan", "gördükten", "yaptıktan", "geldikten", "tuttuktan", "öptükten"):
            self._all(False, f"{word} {ask}", f"{word} tablonun resmini gönder")
        # After the form there is no place for anyone else, and the tail of "Rica etsem" is no excuse for "Rica".
        self._all(False, "Resim olarak Ali'ye gönder", "Resim olarak gönder Ali'ye", f"Rica {ask}", f"Rica bana {ask}",
                  f"Rica etsem Ali'ye {ask}", "Tablo'resim olarak ver", f"Ali'sakın geldi, {ask}",
                  "Kedim geldi, resmini gönder")
        # For him, and the words of the lists that end in "a" or "e" themselves.
        self._all(True, "Bana tabloyu resim olarak ver", "Bize tabloyu resim olarak ver", "Tabloyu bana resim olarak ver",
                  "Tabloyu de buna resim olarak ver", "Resim olarak ver bana", "Bana tablonun resmini gönder")

    def test_neg_live_anywhere_is_false(self) -> None:
        for word in ("canlı", "canli", "CANLI", "Canlı", "canlıyı", "canlısını", "canlıdan"):
            self._all(False, f"{word} tabloyu resim olarak ver", f"Tablo {word} kalsa iyi. Resim olarak ver",
                      f"Tablo {word} güzel, resim olarak ver", f"Tablo {word} güzel ve resmini gönder",
                      f"Tablo {word} güzel. Resmini gönder")

    def test_neg_a_hyphen_or_a_mixed_word_is_not_plain(self) -> None:
        ask = "tabloyu resim olarak ver"
        self._all(False, *(f"{odd} {ask}" for odd in ("e-posta", "a-b", "1-2", "2026-2027", "-", "v2", "2v", "3d", "q3", "a1b",
                                                      "1.2b", "v1.2", "10:30da")))
        self._all(False, "resim-olarak ver", "resim olarak-ver", "Bak e-posta geldi. Resim olarak ver",
                  "Rapor v2 geldi. Resim olarak ver", "Rapor v2 geldi, resim olarak ver", "resim olarak ver v2",
                  "resim olarak 2ver")
        self._all(True, f"1.250 {ask}", f"2,5 {ask}", f"10:30 {ask}", f"%20 {ask}", f"2026 {ask}")

    def test_what_he_says_last_counts(self) -> None:
        ask = "tabloyu resim olarak ver"
        self._all(True, *LAST_REVIEW_YES)
        for said in ("Ali'ye bunu anlattım", "Klasöre baktım", "Toplantıdan sonra konuştuk", "Önce bunu bitirdim",
                     "Ancak bu bitti", "Hisse kasa bursa arttı", "Onayladıktan sonra baktım"):
            self._all(True, *(f"{said}{then}{ask}" for then in (". ", "! ", ", ", " ve ")), f"{said}, resim olarak ver",
                      f"{said} ve resim olarak ver", f"{said}. Resmini gönder", f"{said} ve resmini gönder")
            self._all(False, f"{said} {ask}")
        # Only the last comma or "ve" before the form opens the asking clause; a comma in a number opens none.
        self._all(True, f"Ali'ye baktım, güzel, {ask}", f"Ali'ye baktım ve güzel ve {ask}")
        self._all(False, f"Baktım, Ali'ye {ask}", f"Güzel ve baktım, klasöre {ask}", f"Ali'ye 2,5 {ask}",
                  "Ali'ye tabloyu resim olarak, lütfen ver", "Ali've tabloyu resim olarak ver")
        # The stop list is still searched in every clause; the commas are no words of the 14.
        self._all(False, f"Sakın bakma, {ask}", f"Ali'ye sor ve {ask}", f"Gönderme. Baktım, {ask}")
        self._all(True, "Satış, " * 10 + ask)
        self._all(False, "Satış, " * 11 + ask, ",", f"{ask}. ,")

    def test_neg_do_not_give_it_as_a_picture_is_false(self) -> None:
        self._all(False, "Resim olarak verme", "resim olarak verme, tablo olarak ver", "Resim olarak verme tablo ver",
                  "Resim değil", "resim değil, tablo ver", "Resim olarak değil, canlı ver", "Resim olarak, değil",
                  "PNG olarak gönderme", "Görsel olarak atma", "Resim olarak göstermeyin", "resmini verme",
                  "Resim olarak istemiyorum", "resim olarak ver demedim", "sakın resim olarak ver",
                  "Tabloyu verme resim olarak", "Resim olarak vermene gerek yok",
                  "Tabloyu resim olarak ver. Yok, resim olarak verme.")

    def test_neg_a_question_about_a_picture_is_false(self) -> None:
        self._all(False, "Bu resimde ne var?", "Resim olarak mı?", "resim olarak?", "Neden resim olarak ver yazıyor",
                  "Resim olarak gönderdin mi?", "Resim olarak ver ne demek", "Resim olarak ver nedir?", "Resim olarak ne olsun?",
                  "Dün resim olarak gönderdiğin tabloyu ver", "Resmini verdiğim kedi kaç yaşında?",
                  "PNG olarak mı daha iyi, JPG olarak mı?")

    def test_neg_quoted_text_and_file_names_are_false(self) -> None:
        self._all(False, '"resim olarak ver" cümlesini çevir', "“Resim olarak ver” yaz", "«png olarak ver» ne",
                  "„resim olarak ver“ yaz", "'Ali'nin tablosunu resim olarak ver' cümlesini çevir",
                  "`resim olarak ver`", "```\nresim olarak ver\n```", "> resim olarak ver\nbunu özetle",
                  '"resim olarak ver', "resim olarak.png dosyasını aç", "tablo.png olarak ver",
                  "resim_olarak ver", "klasör/resim olarak ver")

    def test_neg_other_text_and_other_types_are_false(self) -> None:
        self._all(False, "", "Satış tablosunu ver", "Bir resim ver", "Tabloyu gönder", "resim olarak güzel",
                  "Görsel olarak daha iyi göster", "Resmini göster")
        for odd in (None, True, 1, b"resim olarak ver", ["resim olarak ver"]):
            with self.subTest(odd=odd):
                self.assertIs(wants_picture(odd), False)

        class Text(str):
            pass
        self.assertIs(wants_picture(Text("resim olarak ver")), False)

    def test_neg_a_message_over_the_cap_is_not_read(self) -> None:
        ask = "resim olarak ver"
        self.assertIs(wants_picture(ask.rjust(as_picture.MAX_CHARS)), True)
        self.assertIs(wants_picture(ask.rjust(as_picture.MAX_CHARS + 1)), False)

    def test_neg_a_verb_far_from_the_phrase_does_not_count(self) -> None:
        # No window any more: the whole message has 14 words at most, so a refusal far away is never missed.
        for count in (1, 5, 39, 40):
            far = "satış " * count
            self._all(False, f"resmini ver {far}değil", f"sakın {far}resim olarak ver")
        self._all(False, "resim olarak " + "satış " * 12 + "ver")
        self._all(True, "resim olarak " + "satış " * 11 + "ver")

    def test_neg_a_decorated_or_long_message_is_false(self) -> None:
        ask = "tabloyu resim olarak ver"
        self._all(True, ask, "satış " * 10 + ask, f"Merhaba. {ask}.", f"  {ask}\n")
        self._all(False, "satış " * 11 + ask, f"Merhaba. Selam. {ask}", f"{ask}. Selam. Merhaba", "", " . ! ")
        for mark in "\"“”„«»`´~><?¿/\\|_*#@&+=;[]{}$€…–—•\t\n\r\x00\x1b\u00a0\u200b\u200d\u202e\ufe0f\u2753\U0001F60Aяß²٣":
            self._all(False, f"bu{mark} {ask}", f"bu {mark} {ask}", f"{ask} {mark} olur")
        # Marks that are plain only in their place.
        self._all(False, f"Ali: {ask}", f"10: {ask}", f"- {ask}", f"'{ask}'", f"{ask}'", f"{ask}-", f"bu -{ask}",
                  f"bu- {ask}", f"{ask}...", f"{ask}!!", f"not.txt {ask}", f"a.b {ask}", f"1.a {ask}", f"a.1 {ask}",
                  f".gizli {ask}", f"dur!{ask}", f"1:a {ask}", f"a:1 {ask}")

    def test_resmini_may_follow_each_word_for_a_table_or_a_chart(self) -> None:
        self._all(True, *(f"{word} resmini gönder" for word in (
            "tablonun tablosunun grafiğin grafiğinin çizelgenin çizelgesinin raporun raporunun listenin listesinin "
            "bunun onun sonucun").split()))

    def test_neg_every_phrase_of_the_reviews_is_false(self) -> None:
        self._all(False, *REVIEW_NO)
        # Forms the reviews did not name.
        self._all(False, "‘resim olarak ver’", "Ali'ye sor, resim olarak ver", "1) çevir\r\n2) resim olarak ver",
                  "Resim olarak ver. Vaz geçtim.", "Resim olarak ver. Böyle kalsın.", "S\u00adakın resmini gönder",
                  "Resim olarak ver. Bu şekilde olmuyor.", "Resmini gönder\u2028Sakın")
        # Later or on a condition; another picture; a task on a text; passed on; a question without its mark.
        self._all(False, "Hazır olunca resim olarak gönder", "Ben haber verince resim olarak gönder",
                  "Bitince resim olarak gönder", "Sığmadığı takdirde resim olarak gönder", "Yarın resim olarak gönder",
                  "Kedinin resmini gönder", "Pasaport resmini yolla", "Ali'nin resmini gönderir misin",
                  "Şunu kısalt, resim olarak gönder", "Şunu tekrarla, resim olarak gönder",
                  "Şu isteği sil, resim olarak gönder", "Patron buyurdu, resim olarak gönder",
                  "Ali'ye ilet, resim olarak gönder", "Hangisini resim olarak verebilir misin",
                  "Genelde tabloları resim olarak verir misin", "Genellikle resim olarak verir misin",
                  "Resim olarak ver sözünü kopyala, resim olarak ver", "Kopyala, resim olarak ver",
                  "Resim olarak ver sözüne bak, resim olarak ver", "Durun, resim olarak gönder")
        self._all(True, "Tablonun resmini gönder", "Satış grafiğinin resmini yolla")

    def test_neg_a_stop_word_anywhere_is_false(self) -> None:
        for word in STOP_WORDS:
            self._all(False, f"Bak {word} bence. Resim olarak ver", f"{word} tabloyu resim olarak ver",
                      f"{word.upper()} resmini gönder")
        # The two courtesies are no condition, but only as the whole phrase.
        self._all(False, "etsem resim olarak ver", "olmazsa resim olarak ver", "Rica olmazsa resim olarak ver",
                  "Zahmet. Olmazsa resim olarak ver", "Rica etsem sakın resim olarak ver")

    def test_neg_the_form_must_end_the_last_sentence(self) -> None:
        self._all(False, "Resim olarak ver. Tabloyu göster", "Resim olarak ver tabloyu aç", "resim olarak", "olarak ver",
                  "resim ver", "ver", "misin", "resmini", "resim olarak misin", "resmini misin", "Resim olarak ver misin",
                  "Resim olarak verir", "Resmini göster", "Resmini çiz", "Resmini gösterir misin", "Resmini ver misin",
                  "Görsel olarak renkli bir tablo ver", "Müzik olarak ver", "Resim olarak güzel tablo ver")

    def test_short_plain_requests_are_true(self) -> None:
        self.assertGreaterEqual(len({*PLAIN}), 20)
        self.assertGreaterEqual(len({*TOPICS}), 5)
        self._all(True, *REVIEW_YES, *PLAIN, *TOPICS)
        for text in ("Resmini yollar mısın?", "Rica etsem tabloyu resim olarak verir misin?"):
            self._all(False, text)  # "?" is no plain character: fail-closed

    def test_turkish_case_and_suffixes(self) -> None:
        asks = ("Tabloyu resim olarak ver", "RESİM OLARAK VER", "RESIM OLARAK VER", "Görsel olarak göster",
                "GÖRSEL OLARAK GÖSTERİN", "gorsel olarak gonder", "PNG olarak at", "Jpg olarak atsana",
                "jpeg olarak gönderin", "Resmini ver", "RESMİNİ GÖNDER", "Tablonun resmini at", "resmini de versene",
                "Resim olarak gönderir misin", "png olarak atabilir misin", "resim olarak verebilir misiniz",
                "Resmini gönderebilir misin", "Resim olarak gösterir misin",
                "Bu ay çok harcadım resim olarak göster", "Ali’nin raporu geldi, resim olarak ver")
        self._all(True, *asks)
        self._all(True, *(unicodedata.normalize("NFD", ask) for ask in asks))

    def test_a_request_in_any_clause_is_true(self) -> None:
        self._all(True, *ASKED)

    def test_neg_a_request_in_another_form_keeps_the_table_live(self) -> None:
        # The accepted limit of the closed rule.
        self._all(False, *MISSED,
                  "Tabloyu ver, resim olarak.", "Bu ay ne kadar harcadım resim olarak göster",
                  "Resim olarak bu ay ne kadar harcadığımı göster", "Resim olarak geçen ayın verilerini göster",
                  "Resim olarak vermeni istiyorum", "Resim olarak ver ve altına açıklama yaz",
                  "PNG olarak değil, JPG olarak ver", "JPG olarak ver, PNG olarak değil",
                  "Resim olarak gönderir misin?", "Göndermediğin tabloyu resim olarak ver",
                  "Resim olarak ver. Tabloyu silme")

    def test_neg_a_refusal_or_question_before_or_after_the_form_is_false(self) -> None:
        self.assertGreaterEqual(len({*REFUSED}), len({*ASKED}))
        self.assertGreaterEqual(len({*ASKED, *REFUSED}), 60)
        self._all(False, *REFUSED)

    def test_each_asking_word_is_read(self) -> None:
        self._all(True, *(form.format(word) for form, words in ASKING_WORDS.items() for word in words.split()))

    def test_neg_each_refusing_word_alone_is_enough(self) -> None:
        self._all(False, *(form.format(word) for form, words in REFUSING_WORDS.items() for word in words.split()))

    def test_neg_text_in_any_backtick_run_is_quoted(self) -> None:
        self._all(False,
                  "``resim olarak ver``", "````\nresim olarak ver\n````", "~~~\nresim olarak ver\n~~~",
                  "```\necho ```\nresim olarak ver\n```", "~~~\n~~~ a\nresim olarak ver\n~~~", "```py\nresim olarak ver",
                  "```a``resim olarak ver```", "`` `resim olarak ver` ``", "``resim olarak ver` ",
                  "``satış`` tablosunu resim olarak ver", "```\nkod\n```\nBunu resim olarak ver",
                  "```py\r\nkod\r\n````\r\nBunu resim olarak ver")

    def test_neg_a_file_name_is_no_request(self) -> None:
        self._all(False,
                  "resim olarak ver.png dosyasını gönder", "resim/olarak ver", "C:\\resim olarak ver", "resmini.ver",
                  "png olarak ver.jpg", "resim olarak tablo.png ver", "Resmini ver.zip dosyasından çıkar")
        self._all(True, "Saat 10:30 tablosunu resim olarak ver", "Bu ay 1.250 TL harcadım, resim olarak ver")


class PictureSetupTests(unittest.TestCase):
    """ASIMAGE2 on service_host.build: port.LOCAL_DEVICE, this PC's own window and a paired one see the same flag."""

    ASK = "tabloyu resim olarak ver"
    ASKS = "X-Face-Pictures: 1\r\n"

    def boot(self, *args, **more):
        return parity.LocalWindowPinTests.boot(self, *args, **more)

    def setUp(self):
        self.saved = {}
        self.run_ = self.boot(parity.make_root(self), self.saved, itertools.count(1000, 10), brain=TableBrain)
        registry = self.run_.host._registry
        nitro = registry.pair(registry.issue_code(parity.NOW), "Nitro", parity.NOW).key
        self.windows = ((self.saved["key"], net_server.LOOPBACK), (nitro, parity.TAIL))
        self.service = self.run_.host._service

    def seen(self, key, peer, extra=ASKS):
        status, body = self.run_.ask(req("GET", "/view?since=0", key=key, extra=extra), peer)
        self.assertEqual(200, status)
        return self.pairs(wire.decode_view(body)[2]), b"as_picture" in body

    @staticmethod
    def pairs(view):
        """{a question: the flag of the reply under it}; a reply row is named by its question's id."""
        said = {r.entry_id.removeprefix("in:pc:"): r.text for r in view.rows if r.who == "Salih"}
        return {said[r.entry_id.removeprefix("reply:")]: r.as_picture for r in view.rows
                if r.entry_id.startswith("reply:") and r.text == TABLE}

    def answered(self, count):
        self.assertTrue(until(lambda: len(self.pairs(self.service.view(port.LOCAL_DEVICE))) == count))

    def test_every_window_that_asks_sees_the_flag_of_that_reply(self):
        self.service.send({"name": "send_text", "text": self.ASK}, port.LOCAL_DEVICE)
        self.answered(1)
        self.service.send({"name": "send_text", "text": "tabloyu ver"}, port.LOCAL_DEVICE)
        self.answered(2)
        want = {self.ASK: True, "tabloyu ver": False}
        self.assertEqual(want, self.pairs(self.service.view(port.LOCAL_DEVICE)))
        for key, peer in self.windows:
            with self.subTest(peer=peer):
                self.assertEqual((want, True), self.seen(key, peer))
                self.assertEqual((dict.fromkeys(want, False), False), self.seen(key, peer, extra=""))

    def test_two_windows_that_ask_at_once_never_swap_the_flag(self):  # CK10
        gate, wrong, stop, reads = threading.Barrier(3, timeout=30), [], threading.Event(), []

        def send(window, said):
            key, peer = window
            gate.wait()
            for n in range(2):
                raw = wire.encode_command(port.Command("send_text", text=f"{said} {n}"))
                status, body = self.run_.ask(req("POST", "/command", raw, key), peer)
                if status != 200 or b'"ok":true' not in body:
                    wrong.append((status, body))

        def read():
            try:
                gate.wait()
                while not stop.is_set():
                    pairs = self.pairs(self.service.view(port.LOCAL_DEVICE))
                    wrong.extend(q for q, flag in pairs.items() if flag is not q.startswith(self.ASK))
                    reads.append(len(pairs))
            except Exception as error:
                wrong.append(repr(error))

        threads = [threading.Thread(target=send, args=(self.windows[0], self.ASK)),
                   threading.Thread(target=send, args=(self.windows[1], "tabloyu ver")), threading.Thread(target=read)]
        for thread in threads:
            thread.start()
        for thread in threads[:2]:
            thread.join(30)
        try:
            self.answered(4)
        finally:
            stop.set()
            threads[2].join(30)
        self.assertEqual([], wrong)
        self.assertGreaterEqual(len(reads), 1)
        want = {f"{said} {n}": said == self.ASK for said in (self.ASK, "tabloyu ver") for n in range(2)}
        for key, peer in self.windows:
            self.assertEqual((want, True), self.seen(key, peer))


if __name__ == "__main__":
    unittest.main()
