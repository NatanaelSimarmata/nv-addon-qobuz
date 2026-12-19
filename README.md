# nv-addon-qobuz — Qobuz dengan akun berbayar milikmu sendiri

Addon NovarioN untuk katalog **Qobuz**, memakai **langganan berbayar milikmu**.
Tidak ada pool akun orang lain: kredensial tetap di `config.json` di komputermu,
dan tidak pernah dikirim ke pihak ketiga mana pun.

## Yang dilakukan addon

- Login `/user/login` dengan `app_id` + email + password (md5), opsional ditandatangani
  `request_sig` bila kamu punya `app_secret`.
- Mencari lewat `/catalog/search?type=tracks`.
- Meminta URL berkas lewat `/track/getFileUrl` dengan `format_id` sesuai tier keinginan:
  **27** (Hi-Res >96 kHz) → **7** (Hi-Res ≤96 kHz) → **6** (FLAC CD) → **5** (MP3 320).
- **Memverifikasi header berkas CDN lewat `Range`**, jadi kelas `hires`/`lossless` dibuktikan
  dari berkas yang benar-benar dikirim, bukan dari metadata katalog.
- `allowDownloads: 0` di manifest, supaya app tidak menawarkan unduhan.

## Cara pakai

1. `cp config.example.json config.json`, isi `app_id`, `email`, `password`
   (atau `password_md5` bila kamu sudah punya hash-nya).
2. `./run.sh` atau `run.bat` (port default **8791**).
3. Periksa: `curl http://127.0.0.1:8791/qz-selftest` lalu
   `curl "http://127.0.0.1:8791/qz-verify?id=<track_id>&quality=hires"`.
4. Tempel `http://<ip-lan>:8791/manifest.json` di **NovarioN → Pengaturan → Sumber**.

Tanpa kredensial addon tetap hidup: manifest menjawab 200 dengan nama
"(belum dikonfigurasi)", dan `/search` mengembalikan 0 hasil plus petunjuk.
NovarioN tidak akan menerima `AUTH_COOLDOWN` karena kesalahan addon.

## Konfigurasi penting

| Kunci | Arti |
|---|---|
| `app_id` | ID aplikasi Qobuz yang kamu pakai |
| `app_secret` | Opsional; bila ada, permintaan ditandatangani `request_sig` |
| `email`, `password` | Kredensial akun Qobuz **milikmu** (password di-md5 sendiri oleh addon) |
| `password_md5` | Alternatif bila kamu tidak mau menulis password polos |
| `qz_resolve` | Jumlah track yang URL CDN-nya diambil per pencarian (default 12) |
| `qz_verify` | Jumlah track yang header-nya diverifikasi per pencarian (default 2) |
| `qz_timeout` | Timeout HTTP (default 12 s) |

## Batasan yang jujur

- Kualitas audio sebenarnya **belum bisa diverifikasi tanpa langganan aktifmu**;
  pengujian yang kami lakukan hanya membuktikan addon tetap stabil dan jujur tanpa kredensial.
- Endpoint/`app_id` pihak ketiga bisa berubah atau ditutup kapan saja (sebuah endpoint
  publik alternatif pernah menjawab HTTP 429 dan tidak kami pakai).
- Ketentuan layanan tetap milik Qobuz. Addon ini memakai hak yang sudah kamu bayar,
  tidak melewati kontrol akses; kalau penyedia menutup jalurnya, addon ini ikut berhenti.

## Keamanan (v1.1.0)

- **Bind default `127.0.0.1`.** Addon hanya menerima koneksi dari komputer yang
  menjalankannya. Untuk memakai dari HP di jaringan rumah, ubah jadi
  `"host": "0.0.0.0"` di `config.json` (sadar risiko: perangkat lain di jaringan
  yang sama juga bisa memakai addon, aktifkan `token` bila jaringan tidak
  dipercaya).
- **Rute sensitif menuntut `token`** bila `token` diisi: `/search`, `/stream/{id}`,
  `/file/`, `/dav/`, `/raw/`, `/debug/`, `/stats`, `/rescan`, `/reindex`,
  `/health`, `/selftest`. Token dibandingkan dengan `hmac.compare_digest`.
  Cara utama: header `X-Addon-Token` atau `Authorization: Bearer <token>`.
  Parameter `?token=` tetap diterima demi kompatibilitas NovarioN (protokol
  addon hanya bisa menambah parameter query); matikan dengan
  `"allow_query_token": false`.
- **URL berkas tidak memuat token tetap.** `streamURL` yang dikirim ke NovarioN
  memakai tiket sementara (`?k=<exp>.<hmac>`, masa berlaku `ticket_minutes`),
  jadi token aktif tidak pernah muncul di URL yang tercatat di log/perantara.
- **Host header tidak dipercaya mentah.** `public_base` kosong + `Host` tidak
  berbentuk host/port yang sah -> addon memakai `127.0.0.1:<port>`.
  `X-Forwarded-Host` hanya dipakai bila `"trust_forwarded_host": true`.
- **Pesan galat tidak bocor.** HTTP 500 mengirim pesan generik; rincian hanya ke log.
- **`Content-Disposition` di-escape** (tanpa CR/LF/kutip liar).
- **Cache dibatasi**: `cache_max` entri + TTL (`cache_ttl_minutes`), entri terlama dibuang.
