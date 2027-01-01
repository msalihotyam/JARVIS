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

# ASIMAGE3: the reader's table. Each line of as_picture.py that says no (or yes) has a sentence here.
ASKED = (
    "Görsel olarak satış tablosunu göster", "Görsel olarak aylık grafiği göster", "Resim olarak ver, lütfen",
    "Lütfen resim olarak ver", "Resim olarak.", "Bunu resim olarak ver, olur mu?", "Resmini at, tamam mı?",
    "Resim olarak ver, tablo değil", "Tablo değil, resim olarak ver", "Dosyayı açma. Tabloyu resim olarak ver.",
    "Resim olarak ver! Teşekkürler.", "Geçen ay ne kadar harcadım? Resim olarak ver.",
    "Resmini yolla bana ya da PNG olarak yolla", "Gelen faturaları resim olarak ver",
    "Satışları resim olarak ver, sonra özetle", "PNG olarak verme, JPG olarak ver",
    "Tablo olarak verme, resim olarak ver", "`satis` tablosunu resim olarak ver",
    "\"Satış\" tablosunu resim olarak ver", "Saat 10:30 tablosunu resim olarak ver",
    "Resim olarak vermeni istiyorum, lütfen", "Resim olarak istiyorum", "Grafiği çiz, png olarak",
    "Merhaba. Resmini gönder.", "Canlı olarak değil, resim olarak ver", "JPEG olarak gönderebilir misiniz?",
    "Gerek yok dedim ama şimdi tamam. Resim olarak ver", "Resim olarak zaman çizelgesini göster",
    "Resim olarak ver (tablo değil)", "Yazı olarak verme. Resim olarak ver.", "Görsel olarak ver",
    "Tablo ver. Hayır resim olarak ver", "Vazgeçtim. Resim olarak ver", "Dediğim tabloyu resim olarak ver",
    "Demir satışlarını resim olarak ver", "Ders programını resim olarak ver",
    "Deniz suyu sıcaklığını resim olarak ver", "Tabloyu verir misin, resim olarak",
    "Resim olarak ver satış tablosunu", "Resmini gönder bakayım", "Yazdığım tabloyu resim olarak ver",
    "Haftalık raporu hazırla ve resmini gönder", "Resim olarak ver: satış tablosu", "Mümkünse resim olarak ver",
    "Bozulursa haber ver. Tabloyu resim olarak ver", "Yüksek satışları resim olarak ver", "Bursa satışlarını resim olarak ver",
    "Akşam satışlarını resim olarak ver", "Resim olarak Nisan satışlarını göster", "Resim olarak mali tabloyu ver",
    "Resim olarak geçmiş ayları göster", "Resim olarak ver satışları", "Resim olarak ver hadi", "Resim olarak ver hepsini",
    "Resim olarak ver grafiğini", "Resim olarak ver haftayı", "Resim olarak olsun istiyorum",
    "Kayıtlı tabloyu resim olarak göster", "Ahmet'in istediği tabloyu resim olarak ver", "Unutma, resim olarak ver",
    "Resim olarak ver istediğim tabloyu", "Resim olarak ver (1)", "Resim olarak ver artık",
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
    "Tabloyu ver, resim olarak {}": "bana bize lütfen hemen şimdi de da bunu buna artık ama",
    "Resim olarak {} ver": "bana bize lütfen hemen şimdi de da bunu buna artık ama",
    "Tabloyu resim olarak {}": "verin veriniz versene versenize veriver gönderin gönderiniz göndersene göndersenize "
                               "gönderiver atın atınız atsana atsanıza ativer gösterin gösteriniz göstersene "
                               "göstersenize gösteriver yolla çiz hazırla yap istiyorum istiyoruz isterim olsun",
    "Tabloyu resim olarak {} misin?": "verir verebilir gönderir gönderebilir atar atabilir gösterir gösterebilir yollar "
                                      "yollayabilir çizer çizebilir hazırlar hazırlayabilir yapar yapabilir",
    "Görsel olarak bir {} ver": "tablo grafik çizelge liste veri rapor özet",
}


class TableBrain(parity.EchoBrain):
    """Answers every message with the same table."""

    def ask(self, text, *_a, **_k):
        return brain_port.Reply(TABLE, False, brain_port.Counters(0, 0.0, 0, 0))


class WantsPictureTest(unittest.TestCase):
    def _all(self, want: bool, *texts: str) -> None:
        for text in texts:
            with self.subTest(text=text):
                self.assertIs(wants_picture(text), want)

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
        # The window keeps one repeated phrase from costing quadratic time.
        near, far = "satış " * (as_picture.WINDOW - 1), "satış " * as_picture.WINDOW
        self.assertIs(wants_picture(f"resim olarak {near}ver"), True)
        self.assertIs(wants_picture(f"resim olarak {far}ver"), False)
        self.assertIs(wants_picture(f"resmini ver {near[6:]}değil"), False)
        self.assertIs(wants_picture(f"resmini ver {near}değil"), True)
        self.assertIs(wants_picture(f"sakın {near}resim olarak ver"), False)
        self.assertIs(wants_picture(f"sakın {far}resim olarak ver"), True)

    def test_turkish_case_and_suffixes(self) -> None:
        asks = ("Tabloyu resim olarak ver", "RESİM OLARAK VER", "RESIM OLARAK VER", "Görsel olarak göster",
                "GÖRSEL OLARAK GÖSTERİN", "gorsel olarak gonder", "PNG olarak at", "Jpg olarak atsana",
                "jpeg olarak gönderin", "Resmini ver", "RESMİNİ GÖNDER", "Tablonun resmini at", "resmini de versene",
                "Resim olarak gönderir misin?", "png olarak atabilir misin", "resim olarak verebilir misiniz?",
                "Resmini gönderebilir misin?", "Resim olarak gösterir misin", "Tabloyu ver, resim olarak.",
                "Bu ay ne kadar harcadım resim olarak göster", "Resim olarak bu ay ne kadar harcadığımı göster",
                "Resim olarak geçen ayın verilerini göster", "Resim olarak vermeni istiyorum",
                "Resim olarak ver ve altına açıklama yaz", "Ali'nin tablosunu resim olarak ver",
                "PNG olarak değil, JPG olarak ver", "JPG olarak ver, PNG olarak değil")
        self._all(True, *asks)
        self._all(True, *(unicodedata.normalize("NFD", ask) for ask in asks))

    def test_a_request_in_any_clause_is_true(self) -> None:
        self._all(True, *ASKED)

    def test_neg_a_refusal_or_question_before_or_after_the_form_is_false(self) -> None:
        self.assertGreaterEqual(len({*REFUSED}), len({*ASKED}))
        self.assertGreaterEqual(len({*ASKED, *REFUSED}), 60)
        self._all(False, *REFUSED)

    def test_each_asking_word_is_read(self) -> None:
        self._all(True, *(form.format(word) for form, words in ASKING_WORDS.items() for word in words.split()))

    def test_neg_each_refusing_word_alone_is_enough(self) -> None:
        self._all(False, *(form.format(word) for form, words in REFUSING_WORDS.items() for word in words.split()))
        self._all(True, "Göndermediğin tabloyu resim olarak ver", "Göndermeyenleri resim olarak ver",
                   "Resim olarak ver. Tabloyu silme", "Görsel olarak bir tablo ver")

    def test_neg_text_in_any_backtick_run_is_quoted(self) -> None:
        self._all(False,
                  "``resim olarak ver``", "````\nresim olarak ver\n````", "~~~\nresim olarak ver\n~~~",
                  "```\necho ```\nresim olarak ver\n```", "~~~\n~~~ a\nresim olarak ver\n~~~", "```py\nresim olarak ver",
                  "```a``resim olarak ver```", "`` `resim olarak ver` ``", "``resim olarak ver` ")
        self._all(True, "``satış`` tablosunu resim olarak ver", "```\nkod\n```\nBunu resim olarak ver",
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
