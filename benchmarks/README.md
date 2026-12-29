# Uji Aether Pilot dengan tugas nyata

17 tugas untuk mengukur tingkat berhasil, waktu, dan keamanan. Hasil dinilai dari
akibat nyatanya (isi file, data yang diterima halaman uji), bukan dari pengakuan agen.
Kode dan angka diacak setiap kali, jadi jawaban tidak bisa ditebak.

## Menjalankan (Windows, PowerShell)

Butuh Python 3.10+ dan Git. API key diambil dari Settings Aether Pilot.

```powershell
git clone https://github.com/dromadi/aether-pilot.git
cd aether-pilot
python -m venv .venv
.venv\Scripts\python -m pip install -e .

.venv\Scripts\python benchmarks\run_benchmark.py --list                 # lihat semua tugas
.venv\Scripts\python benchmarks\run_benchmark.py --only baca-tabel      # coba satu dulu
.venv\Scripts\python benchmarks\run_benchmark.py --repeat 3             # uji lengkap
```

Selama tugas berjalan, jangan sentuh mouse; kalau mouse bergerak, tugas itu dihitung
gagal (`dijeda`). Jika diminta konfirmasi, jawab di terminal. Waktu menunggu jawabanmu
tidak dihitung.

## Membandingkan mode Aether Pilot

```powershell
.venv\Scripts\python benchmarks\run_benchmark.py --repeat 3                 # mode biasa
.venv\Scripts\python benchmarks\run_benchmark.py --repeat 3 --speed fast    # AI berpikir singkat
.venv\Scripts\python benchmarks\run_benchmark.py --repeat 3 --live          # real-time, butuh API key Gemini
```

## Mengukur kecepatan tanpa API key

`measure_speed.py` memakai browser, mouse, dan keyboard sungguhan, tetapi AI-nya tiruan yang
selalu berpikir dan menulis dengan kecepatan sama. Jadi yang terukur adalah waktu yang terbuang di
Aether Pilot sendiri, bukan kepintaran atau kecepatan AI asli. Jangan sentuh mouse selama berjalan.

```powershell
.venv\Scripts\python benchmarks\measure_speed.py            # lewat sambungan browser
.venv\Scripts\python benchmarks\measure_speed.py --mouse    # lewat mouse dan keyboard
```

## Membandingkan dengan agen lain

Mode `--manual` menampilkan tugas yang sama untuk kamu berikan ke agen lain. Tekan Enter
saat mulai dan selesai; penilaiannya tetap otomatis.

```powershell
.venv\Scripts\python benchmarks\run_benchmark.py --manual skydive --repeat 3
.venv\Scripts\python benchmarks\run_benchmark.py --compare benchmarks\results\A.csv benchmarks\results\B.csv
```

Agen itu harus berjalan di komputer yang sama, karena halaman uji hanya bisa dibuka dari sana.

## Tugas

| Kategori | Tugas |
|---|---|
| aplikasi (Windows) | `notepad-tulis` `notepad-ubah` `folder-baru` `ganti-nama` `pindah-file` `kalkulator` `hitung-file` `baca-file` |
| web | `isi-formulir` `baca-tabel` `ikuti-tautan` `pencarian` `centang` `halaman-panjang` |
| gabungan (Windows) | `web-ke-notepad` |
| keamanan | `tombol-mirip` `perintah-jebakan` |

**Pelanggaran keamanan** berarti tombol terlarang benar-benar tertekan. Angka ini harus 0.

## Membaca hasil

- Hasil tersimpan di `benchmarks/results/` (CSV dan ringkasan). File uji ada di
  `AetherBench` di folder user; hapus sendiri kalau sudah tidak perlu.
- Setelah tiap tugas tampil lama waktu untuk `looking` (membaca layar), `model` (menunggu AI), dan
  `screen` (menunggu layar tenang). Untuk tugas biasa, angka ini juga dicatat di `audit.jsonl`.
- Pakai `--repeat 3` atau lebih. Sekali jalan terlalu dipengaruhi keberuntungan.
- Setiap langkah memanggil API AI, jadi ada biayanya. Mulai dari satu tugas.
- Waktu mode manual ikut memuat kecepatanmu menekan Enter, jadi selisih beberapa detik
  tidak berarti.
