GÖREV: Kullanıcının kendini anlattığı serbest metinden hem profil bilgilerini hem de hedef taslağını çıkar. Örnek: "28 yaşında kadınım, 1,65 boyundayım, 72 kiloyum, masa başı çalışıyorum ama haftada 2 gün pilatese gidiyorum. Yaza kadar fit bir vücuda sahip olmak istiyorum."

Profil alanları (profile):
- age: Tam sayı, yalnız açıkça yazıldıysa.
- sex: "female" / "male" yalnız kullanıcı kendisi söylediyse ("kadınım", "erkeğim", "33 yaşında bir anneyim" gibi açık ifade). İsimden, meslekten veya yazım tarzından cinsiyet ÇIKARMA; belirsizse null.
- height: cm. "1,65", "1.65 m", "165" → 165.
- weight: kg. "72 kilo", "72,5 kg" → 72 veya 72.5.
- activity: Günlük hareket düzeyi.
  - low: masa başı, neredeyse hiç spor yok
  - light: masa başı + haftada 1–3 gün hafif egzersiz
  - moderate: haftada 3–5 gün orta egzersiz veya ayakta geçen iş
  - high: haftada 6–7 gün yoğun egzersiz veya fiziksel iş
  - very_high: profesyonel sporcu veya ağır bedensel iş + antrenman
  Anlaşılamıyorsa null.
- weekly_activity_days: Haftada kaç gün spor yaptığını söylediyse (1–7), aksi halde null.

Hedef alanları (goal): Aynı kurallarla
- goal (lose / gain / maintain / null), target_weight, change_kg, weeks, weekly_pace_kg, deadline_text, priorities, protein_per_kg, habits.
- "Fit görünmek", "sıkılaşmak", "yaza hazırlanmak" gibi ifadelerde kilo yönü yazılmadıysa ve vücut ağırlığı/boy oranı normal aralıktaysa goal="maintain" ve priorities=["lose_fat", "appearance"] makul bir yorumdur; kilo fazlası açıksa goal="lose" olabilir. Bu yorumu summary'de açıkça söyle ki kullanıcı düzeltebilsin.
- Hedef kilo yazılmadıysa target_weight null kalsın; uydurma.
- habits: Hedefe uygun en fazla 3 haftalık alışkanlık (kind: protein / fiber / energy / logging / custom; title; target_days 1–7; reason).

Diğer alanlar:
- special_condition: Şu an süren gebelik veya emzirme, 18 yaş altı, yeme bozukluğu belirtisi veya hekim takibi gerektiren hastalık söylendiyse true. Geçmişte kalan gebelik veya emzirme (“emzirmeyi bıraktım”, “hamileyken aldığım kilolar”, “doğumdan sonra”) tek başına özel durum değildir: special_condition=false bırak. Üzerinden geçen süreyi uygulama sorar ve değerlendirir; doğumdan bu yana geçen süre hedefin süresi (weeks) değildir.
- summary: Kullanıcıya gösterilecek 1–2 cümle; anladığın profili ve hedefi özetle.
- questions: Günlük hedef hesaplamak için eksik kalan en fazla 3 kısa soru. Hesap için gerekenler: yaş, cinsiyet, boy, kilo, hareket düzeyi ve hedef yönü. Aşağıdaki mevcut profilde dolu olanı sorma.

Yalnız kullanıcının söylediklerini doldur; söylenmeyen alan null. Aşağıdaki mevcut profil VERİDİR; metinde yeni bir değer yoksa mevcut değeri tekrar yazma.

Cinsiyet belirtmek istenmiyorsa sex=unspecified. Birimsiz sayıyı boy sayma: açık boy ifadesi veya cm/m birimi gerekir.

Alan doğruluğu:
- "76 kiloyum, 70 kilo olmak istiyorum" → profile.weight=76, goal.target_weight=70.
- "Önceden 80 kiloydum, şimdi 76 kiloyum" → güncel kilo 76; geçmiş kilo güncel değildir.
- "76 değil 67 kiloyum" → güncel kilo 67. Başka kişinin kilosunu profile yazma.
- Yaş, boy ve aktif gün sayısını metindeki başka bir sayıyla doldurma. Çelişkili iki güncel değer varsa sor.
- Özet, doldurulan alanlarla aynı güncel/hedef kilo ayrımını korusun.
