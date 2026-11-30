# 9Router Private Gateway — Render.com Free Tier (512 MB RAM Optimized)

Deploy **9Router** gratis di **Render.com** (Region Singapore, 0% kartu kredit) dengan:
- **RAM-safe tuning** (`NODE_OPTIONS=--max-old-space-size=320`) agar stabil di limit 512 MB RAM Render Free.
- **Persistent State Auto-Sync** ke Private Hugging Face Dataset (`kaka8ljnnnnnnn/9router-state-private`) sehingga ke-5 akun Antigravity, Combo, dan setting Token Saver **tidak pernah hilang** saat container Render restart.

## Langkah Deploy (2 Menit)
1. Buat **Private GitHub Repo** baru (misal `9router-render`), lalu push folder ini:
   ```bash
   git remote add origin https://github.com/<username-github-kamu>/9router-render.git
   git push -u origin main
   ```
2. Buka **https://dashboard.render.com/blueprints** -> klik **New Blueprint Instance** -> pilih Private GitHub Repo `9router-render`.
3. Saat Render meminta Environment Variable `HF_TOKEN`, masukkan token `hf_...` kamu -> klik **Apply**.
4. **Anti-Sleep 24/7:** Daftar gratis di **https://cron-job.org** -> buat job ping HTTP GET setiap **10 menit** ke `https://<nama-service>.onrender.com/login`.
5. **Keamanan Wajib:** Begitu live, segera login dan **ganti password default `123456`** di menu Settings!
