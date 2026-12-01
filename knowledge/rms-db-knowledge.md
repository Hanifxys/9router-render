# RMS & SOBI PostgreSQL Database Knowledge Base (EDB Postgres 16.2)

> **Purpose:** Compact schema reference for SQL generation (Chatbot `yuuhu`).
> **Note:** In Production, replace schema `app_rms_pre` with `app_rms` if targeting prod DB (`oplolyta`). Always filter partitioned tables by their partition key (`created_at` / `transaction_created_at` / `changed_at`) for fast partition pruning.

---

## 1. Schema `app_rms_pre` (RMS / Ajak Teman)

### Core Users, Roles & Wilayah
- `at_m_users` (`id` PK, `user_id`, `role_id` [2=Agent], `nama`, `username`, `email`, `hp`, `is_aktif`, `is_deleted`, `is_verified_email`, `is_verified_hp`, `is_blocked`, `referral_code`, `kota_id`, `approver_area_id`, `resourcereg_id`, `created_at`, `updated_at`, `deleted_at`)
- `at_m_users_temp` (staging/approval user registration: `id` PK, `approval_status`, `approval_notes`, `nama`, `email`, `hp`, `referral_code`, `is_downline`, `downline_program`, `upline_id`)
- `at_m_user_verify` (`id` PK, `user_id`, `id_card` UNIQUE, `job`, `is_approved`, `status`)
- `at_m_user_linkaja` (`id` PK, `user_id`, `no_linkaja` — UNIQUE `(user_id, no_linkaja)`)
- `at_m_upline` (`agent_id`, `agent_upline1..5`, `program_id`)
- `at_m_role` (`id` PK, `nama`, `is_deleted`)
- `at_m_area` (`id` PK, `nama`, `is_deleted`)
- `at_m_region` (`id` PK, `nama`, `is_deleted`)
- `at_m_kota` (`id` PK, `area_id`, `region_id`, `nama`, `is_deleted`)
- `at_m_branch` (`id` PK, `user_id`, `name`, `address`)
- `mv_kota` (**Materialized View**): joins `at_m_kota` + `at_m_area` (`area_nama`) + `at_m_region` (`region_nama`).
- `at_m_channel` (`id` PK, `nama`, `kode`, `is_aktif`, `is_deleted`, `client_id`)
- `at_m_channel_users` (`user_id`, `channel_id` PK)
- `at_m_mfa` (`id` PK, `username`, `secret`, `is_active`, `is_deleted`)
- `at_m_otp_user` (`id` PK, `user_id`, `otp_hash`, `expired_at`, `attempt_count`, `is_used`)
- `at_m_otp_resend_attempts` (`id` PK, `email`, `resend_count`, `last_resend_at`, `next_resend_available_at`)
- `token_blacklist` (`jti` PK, `expires_at`)

### Programs, Products & Packages
- `at_m_program` (`id` PK, `nama`, `kode`, `tgl_start`, `tgl_end`, `kategori_program_id`, `brand_id`, `area_id`, `maksimum_jumlah_poin`, `budget_per_program`, `remaining_budget_program`, `minimum_poin_redeem`, `harga`, `is_aktif`, `is_deleted`, `approval_status`, `is_subsidi`, `is_termin`, `is_mla`, `promo_id`, `url_code`)
  - *Trigger:* auto-deactivates (`is_aktif = 0`) when `remaining_budget_program <= 0`.
- `at_m_program_agent` (`id` PK, `program_id`, `agent_id`, `referral_code`, `is_aktif`, `is_blocked`, `approval_status`, `is_downline`, `is_merchant`, `branch_id`)
- `at_m_program_paket` (`id` PK, `program_id`, `paket_id`, `poin`, `customer_bonus`, `value`, `sales_fee1..4`, `is_aktif`, `is_blocked`)
- `at_m_program_channel` (`id` PK, `program_id`, `channel_id`, `is_aktif`, `is_blocked`)
- `at_m_program_brand` (`id` PK, `program_id`, `brand_id`, `is_aktif`)
- `at_m_program_kategori` (`id` PK, `program_id`, `kategori_id`, `is_aktif`)
- `at_m_program_poin` (`id` PK, `program_id`, `tgl_start`, `tgl_end`, `poin`, `is_deleted`)
- `at_m_program_wording` (`id` PK, `program_id`, `wording`, `is_aktif`)
- `at_m_program_payment_bank` (`id` PK, `bank_id`, `program_id`) & `at_m_program_payment_term` (`id` PK, `term`, `program_id`, `payment_bank_id`)
- `at_m_kategori_program`, `at_m_paket` (`id`, `nama`, `kode`, `harga`, `kategori_program_id`, `brand_id`), `at_m_kategori_paket`, `at_m_produk`, `at_m_produk_kategori`, `at_m_produk_tipe`, `at_m_multibrand`, `at_m_bank`
- History/log tables: `at_m_program_history`, `at_m_program_log`, `at_m_program_paket_history`, `at_m_program_channel_history`, `at_m_program_brand_history`, `at_m_program_kategori_history`, `at_m_program_wording_history`, `at_m_program_payment_bank_history`, `at_m_program_payment_term_history`
- `at_m_sales_fee_multi_agent` (`id` PK, `program_id`, `level_fee`, `sales_fee1..6`, `is_aktif`) & `at_m_sales_fee_type`

### Points, Transactions, Sales & Redeem
- `at_m_poin` (**Current User Balance**: `id` PK, `user_id` UNIQUE active, `jumlah_poin`, `total_poin_masuk`, `total_poin_keluar`, `version` [optimistic lock], `expired_setting_id`, `deleted_at`)
- `at_m_poin_history` (archived balances moved by `CALL app_rms_pre.move_poin_history()`)
- `at_m_poin_log` (`id` PK, `user_id`, `paket_id`, `program_id`, `table_id`, `table_name`, `tipe`, `jumlah_poin`, `is_mla`, `created_at`)
- `at_m_poin_transaction` (**PARTITIONED BY RANGE `created_at`** — monthly `2026_02..2026_12`):
  - Columns: `id`, `transaction_id`, `user_id`, `transaction_type` (`'ADD'`, `'REDEEM'`), `amount`, `balance_before`, `balance_after`, `status` (`'PENDING'`, `'SUCCESS'`, `'FAILED'`, `'CANCELLED'`), `description`, `metadata` (jsonb), `reference_table`, `reference_id`, `linkaja_number`, `processed_at`, `created_at`, `deleted_at`
- `at_m_poin_transaction_detail` (**PARTITIONED BY RANGE `transaction_created_at`**):
  - Columns: `id`, `transaction_id` (joins `at_m_poin_transaction.id`), `transaction_created_at` (joins `at_m_poin_transaction.created_at`), `detail_type`, `amount`, `program_id`, `paket_id`, `referral_code`, `referee_phone`, `metadata`
- `at_m_poin_audit_log` (**PARTITIONED BY RANGE `changed_at`**):
  - Auto-populated by `audit_trigger_func()` on `at_m_poin` and `at_m_poin_transaction`.
- `at_m_penjualan` (`id` PK, `agent_id`, `program_id`, `paket_id`, `customer_id`, `msisdn`, `kota_id`, `area_id`, `region_id`, `branch_id`, `jumlah_poin`, `is_verified`, `is_redeemed`, `tgl`, `tgl_aktif`, `tgl_pembayaran`, `referral_code`, `program_referral_code`, `channel_name`, `amount`, `total_sales_fee`, `sales_fee1..10`, `payment_date1..10`, `is_aktif`, `is_deleted`)
- `at_m_penjualan_salah` (failed/invalid sales rows with `note`)
- `at_m_redeem` (`id` PK, `user_id`, `redeem_id`, `jumlah_poin`, `nilai_poin`, `admin_fee`, `sales_fee`, `pph_percentage`, `pph_amount`, `msisdn`, `tujuan` [default `'Link Aja'`], `status`, `transaction_id`, `transaction_date`, `is_deleted`)
- `at_m_redeem_jobs` (`id` PK, `redeem_id` UNIQUE, `metadata` jsonb, `status`, `retry_count`)
- `at_m_reserve` (`trx_id` PK, `msisdn`, `refcode`, `status` IN `('OPEN','INPROGRESS','COMPLETED','CANCELLED')`, `event_time`, `created_at`)
- `at_m_setting` (`id` PK, `poin`, `minimum_poin_redeem`, `admin_fee`, `expired_start_date`, `expired_end_date`, `is_active`, `threshold_expired_poin`)

### Kafka, Order Logs, Ticketing & Misc
- `at_m_consume_kafka_log` (**PARTITIONED BY RANGE `created_at`** — `y2025m01..y2026m12`): `id`, `sender`, `referral_code`, `msisdn`, `tanggal`, `bid`, `bonus_customer`, `result_status`, `result`, `created_at`
- `at_m_consume_kafka_rcerror_log`, `at_m_consume_kafka_nonrcerror_log`
- `at_m_kafka_trans` (`id` PK, `agent_id`, `referral_code`, `kafka_id`, `transaction_id`, `workflow_id`, `sender`, `msisdn`, `program_id`, `paket_id`, `tanggal`) & `at_m_kafka_trans_info`
- `at_m_submit_order_log`, `at_m_trans_check_log`, `at_m_refcode_validation_log`, `at_m_pg_event_payment`
- `at_m_tiket` (`id` PK, `tiket_id`, `kategori_id`, `agent_id`, `deskripsi`, `last_status`, `feedback_rate`), `at_m_tiket_kategori`, `at_m_tiket_replies`, `at_m_template_ticket`
- `at_m_notification_center`, `at_m_campaign`, `at_m_email_campaign`, `at_m_shortlink`, `at_m_sosmed_share`, `at_m_file`, `at_m_customer`

### Key Views & Stored Procedures (`app_rms_pre`)
- **View `agent_performance_views`**: Active agents (`role_id = 2`, `is_aktif = 1`) with `total_point` & `total_claim` from `at_m_poin_transaction` (`transaction_type = 'ADD'`, `status = 'SUCCESS'`).
- **Functions / Procedures:**
  - `sp_add_points(p_user_id, p_amount, p_description, p_reference_table, p_reference_id, p_metadata, p_created_by)`
  - `sp_redeem_points_pending(p_user_id, p_amount, p_description, p_reference_table, p_reference_id, p_metadata, p_created_by, p_linkaja_number)`
  - `sp_confirm_redeem_transaction(p_transaction_id, p_confirmed_by, p_confirmation_metadata)`
  - `sp_cancel_redeem_transaction(p_transaction_id, p_cancelled_by, p_cancellation_reason, p_cancellation_metadata)`
  - `sp_add_transaction_detail(...)`, `sp_get_transaction_with_details(p_transaction_id)`, `sp_get_balance_with_lock(p_user_id)`, `sp_check_duplicate_transaction(...)`
  - `create_transaction_partition()`, `detach_old_partitions(months_to_keep)`, `create_monthly_partition(table_name, start_date)`, `move_poin_history()`

---

## 2. Schema `sobi` (SOBI / IndiHome Referral — UUID PKs)

### Core Agents, Users & Territory
- `agents` (`id` uuid PK, `code`, `referral_code`, `full_name`, `email`, `phone_number`, `ih_number`, `branch_id`, `agent_status_id`, `agent_autoblock_status_id`, `is_verified`, `is_active`, `is_deleted`, `created_date`)
- `agent_statuses`, `agent_autoblock_statuses`, `agent_autoblock_flags`, `agent_segments`, `agent_prefixes`, `agent_ranks`, `agent_reserves`, `agent_files`
- `users` (`id` uuid PK, `role_id`, `name`, `email`, `username`, `phone_number`, `code`, `is_active`, `is_deleted`, `last_login`), `roles`, `menus`, `role_permissions`, `user_tokens`
- Territory hierarchy: `areas` → `regions` (`area_id`) → `branchs` (`region_id`) → `clusters` (`branch_id`) → `cities` (`cluster_id`) → `districts` (`city_id`) → `sub_districts` (`district_id`)

### Points, Orders, Billing & Programs
- `points` (`id` uuid PK, `agent_id`, `point_type_id`, `point_status_id`, `point_category_id`, `transaction_id`, `sobi_transaction_id`, `order_id`, `order_type`, `order_status`, `order_status_date`, `ih_number`, `bid`, `point`, `amount`, `price`, `year`, `is_verified`, `linkaja_inquiry`, `linkaja_confirmation`, `linkaja_verify`, `commitment_period`, `seq_bill_payment`, `created_date`)
- `point_types`, `point_statuses`, `point_categories`
- `bill_payments` (`id` PK, `agent_id`, `program_id`, `account_number`, `msisdn`, `ih_number`, `amount`, `payment_date`, `is_point_processed`, `point_id`) & `bi_bill_payments` (`order_id`, `referral_code`, `ih_number`, `bill_payment_1..12`)
- `programs` (`id` PK, `code`, `name`, `start_date`, `end_date`, `program_incentive_type_id`, `program_status_id`, `is_active`, `is_deleted`), `program_ao_price_based`, `program_ao_special_index`, `program_mo_price_based`, `program_mo_special_index`, `program_billing_payments`, `program_coupons`, `program_incentive_points`
- `products` (`id` PK, `bid`, `name`, `speed`, `category`, `sub_category`, `price`, `base_point`, `potential_point`, `deleted_date`), `product_prefixes`, `product_pdd`, `product_prefix_pdd`
- `communities`, `community_agents`, `community_activities`, `community_ranks`, `multilevels`, `multilevels_v2`, `multilevel_rules`, `multilevel_rule_periodes`
- `gamifications`, `gamification_tiers`, `gamification_discounts`, `coupons`
- `setting_redeems`, `setting_redeem_enables`, `setting_autoblocks`, `pdd_configurations`, `linkaja_request_logs`, `digipos_callback_logs`, `audit_logs`

---

## 3. Schema `rms` (Minimal Shared Config)
- `rms.pdd_configurations`, `rms.pdd_configuration_histories`, `rms.agent_autoblock_statuses`, `rms.bi_bill_payments_temp`

---

## 4. SQL Generation Rules for Chatbot
1. Always qualify table names with schema (`app_rms_pre.` / `app_rms.` or `sobi.`).
2. Never use `SELECT *` on large/log tables; always select explicit columns and add `LIMIT 100` by default.
3. For partitioned tables (`at_m_poin_transaction`, `at_m_poin_transaction_detail`, `at_m_poin_audit_log`, `at_m_consume_kafka_log`), **always include a date filter** on `created_at` / `transaction_created_at` / `changed_at`.
4. Filter soft-deleted rows: `is_deleted = 0` or `deleted_at IS NULL` (in `app_rms_pre`) and `is_deleted = false` (in `sobi`).
5. Never query `*_backup_*`, `*_bak*`, or `*_tmp` tables unless explicitly requested.
