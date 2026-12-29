# Catatan kerja Aether Pilot

Baca [aturan agen](AGENTS.md) sebelum menulis. Catatan ini publik.
Letakkan tugas terbaru di atas. Pertahankan catatan agen lain.

## Templat

```md
### YYYY-MM-DD — Tugas — agen atau peran — status
- Tindakan dan alasan — Apa yang berubah dan mengapa?
- Verifikasi — Apa yang lulus, gagal, dilewati atau belum diuji?
- Sisa pekerjaan — Apa yang perlu dilanjutkan dan oleh siapa?
```

## Riwayat

### 2026-12-29 — Tampilan ringkas — Claude Code — rancangan di cabang kerja, menunggu penilaian pemilik

- **Tindakan dan alasan** — Pemilik membandingkan jendela kita dengan kartu kecil aplikasi pesaing.
  Bilah 920 piksel diganti kartu 460 piksel: kotak perintah, jawaban yang besar, dan satu tombol
  menu. Stop, Mute dan End Live tidak pernah masuk menu. Aturan keamanan tidak berubah. Letaknya
  tetap di bawah tengah supaya tidak menutupi tab dan alamat browser, yang juga dipakai agen.
- **Verifikasi** — Ruff dan seluruh tes lulus di Linux. Jendela dicoba dengan mouse sungguhan di layar
  virtual. Belum dilihat di Windows dan macOS.
- **Sisa pekerjaan** — Menunggu penilaian pemilik. Uji Antigravity di Windows juga masih berjalan:
  pemasangan berhasil, tetapi percakapan di proyek awan tidak bisa memakai alat di komputer.

### 2026-12-29 — Izin pencarian aplikasi — Codex — PR #9 sudah di `main`

- **Tindakan dan alasan** — Mengonfirmasi status PR #9 setelah peninjauan. Isi commit
  `e218ff8` sama dengan yang diuji di `ffba542`. PR #10 menyusul di `6edd1b6`.
- **Verifikasi** — Kelima pemeriksaan GitHub untuk masing-masing PR lulus di Linux, Windows dan macOS.
  Di Linux pada `6edd1b6`, Ruff dan 452 tes lulus. Tiga tes khusus Windows dilewati.
- **Sisa pekerjaan** — Uji langsung koneksi Claude atau ChatGPT dan Esc dua kali di Windows.
  Kedua perbaikan menunggu v2.2.1 dan belum tersedia di v2.2.0.

### 2026-12-29 — Esc dua kali di aplikasi Linux — Claude Code — PR #10

- **Tindakan dan alasan** — Di AppImage v2.2.0, Esc dua kali dan tombol pintas tidak bekerja karena
  bagian `pynput` untuk Linux tidak ikut terbungkus: mesin pembuatnya tidak punya layar. Bagian itu
  sekarang disebut satu per satu, proses rilis memeriksanya, dan aplikasi memberi tahu kalau Esc
  tidak bisa dipakai.
- **Verifikasi** — Aplikasi hasil build lama dan baru dijalankan di layar virtual. Yang lama
  mengabaikan Esc, yang baru langsung berhenti. Isi berkas Windows dan macOS v2.2.0 lengkap.
- **Sisa pekerjaan** — PR #9 ditinjau, tesnya terbukti gagal di kode lama, lalu digabungkan. Rilis
  v2.2.1 menunggu perbaikan lain; sampai itu terbit, pemakai Linux belum mendapat perbaikan ini.
  Esc di macOS dan Wayland belum dicoba langsung.

### 2026-12-29 — Konsistensi izin masukan — Codex — siap ditinjau

- **Tindakan dan alasan** — Menyamakan pemeriksaan izin di pencarian aplikasi.
  Menyiapkan formulir tes Chromium tanpa URL data agar tetap berjalan di browser terkelola.
- **Verifikasi** — Satu kasus regresi gagal di `8f66b74` sebelum perbaikan. Setelahnya,
  Ruff dan kompilasi lulus, 451 tes Linux lulus termasuk Chromium, 3 khusus Windows dilewati.
- **Sisa pekerjaan** — Tinjau PR dan periksa hasil CI lintas sistem.

### 2026-12-29 — Perbaikan keamanan dan bug, PR #4 sampai #7 — Claude Code — di `main`

- **Tindakan dan alasan** — Menutup celah pada pengaman dan memeriksa dua laporan audit dari agen
  lain; yang terbukti diperbaiki (PR #6). Menambah tindakan selagi model menulis dan Live tanpa
  headphone (PR #4), serta tombol Connect Antigravity (PR #5). Menaikkan versi ke 2.2.0 (PR #7).
- **Verifikasi** — Semua tes lulus di Windows, Linux dan macOS lewat CI. Uji browser, Live dan MCP
  memakai model tiruan lulus di Linux. Pembuatan aplikasi untuk ketiga sistem berhasil.
- **Sisa pekerjaan** — Belum diuji: model dan API key asli, Gemini Live asli, mikrofon, aplikasi
  Claude dan ChatGPT asli, serta ponsel Android sungguhan. Status rilis: lihat halaman Releases.

### 2026-12-29 — Panduan catatan publik — Codex — siap ditinjau

- **Tindakan dan alasan** — Meringkas aturan dan templat agar mudah dibaca serta melindungi
  informasi pribadi. Memisahkan dokumentasi dari perubahan aplikasi dan rilis.
- **Verifikasi** — Tautan, isi publik, Ruff dan penggabungan dengan PR #7 di `a8e54ab` diperiksa.
- **Sisa pekerjaan** — Belum di-push karena syarat tes sebelum commit. Peninjau dapat
  menambahkan catatannya sendiri. Dokumentasi tidak menghalangi rilis.

### 2026-12-29 — Dokumentasi lintas agen — Codex — draf awal

- **Tindakan dan alasan** — Menambahkan aturan bersama agar agen berikutnya tahu pekerjaan sebelumnya.
- **Verifikasi** — Tautan dan format Markdown diperiksa. Tidak ada perubahan aplikasi pada tugas ini.
- **Sisa pekerjaan** — Templat awal diringkas pada entri di atas.

### 2026-12-29 — Lingkungan pengembangan Linux — Codex — diuji lokal

- **Tindakan dan alasan** — Menyiapkan Python 3.12, GCC, PortAudio dan layar virtual untuk
  pengujian tanpa perangkat fisik. Menyimpan draf instalasi dan startup cloud.
- **Verifikasi** — Pemeriksaan sistem, Ruff, kompilasi, jendela awal dan MCP berhasil.
  Pada salinan kerja dengan perubahan lokal terpisah, 449 tes lulus, 3 khusus Windows
  dilewati dan 1 gagal karena kebijakan Chromium. Uji HTTP lokal terpisah lulus.
- **Sisa pekerjaan** — Ulangi tes Chromium di lingkungan yang mendukung halaman uji.
  Model berbayar dan perangkat fisik belum diuji.
