# Grafik biçimi

Bir sayı karşılaştırmasını ya da eğilimi göstermek yararlıysa yanıta dili chart olan bir kod bloğu ekleyin. Bloğun içi tek bir JSON nesnesidir ve tam olarak şu dört anahtarı taşır:

- "type": "bar" ya da "line"
- "title": metin, en çok 80 karakter
- "labels": en çok 50 metin, her biri en çok 40 karakter
- "series": 1 ile 4 arası seri; her seri tam olarak {"name": en çok 40 karakter, "values": sonlu sayılar}; values uzunluğu labels uzunluğuyla aynıdır

Bloğun tamamı en çok 8 KiB olur. Bilinmeyen ya da eksik anahtar, NaN veya Infinity, true/false değer ya da uzunluk uyuşmazlığı olursa grafik çizilmez, blok kod olarak görünür; yarım grafik yoktur. Telegram'da blok yerine tek satır "[grafik: PC'de]" görünür.

Örnek:

```chart
{"type": "bar", "title": "Aylık satış", "labels": ["Oca", "Şub", "Mar"], "series": [{"name": "2026", "values": [12, 15.5, 9]}]}
```

- Emoji kullanma; vurgu gerekiyorsa düz metin kullan.
