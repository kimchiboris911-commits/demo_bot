// Private application API for the Telegram bot.
// All privileged database access stays inside this Edge Function.
const EXPECTED_KEY_SHA256 = "6c4090d142a01ae56771059065393a375bc928dbf0ee1d620b5407dedb481053";
const encoder = new TextEncoder();
const supabaseUrl = Deno.env.get("SUPABASE_URL") ?? "";

function getAdminApiKey(): { key: string; legacy: boolean } {
  const secretKeysRaw = Deno.env.get("SUPABASE_SECRET_KEYS");
  if (secretKeysRaw) {
    try {
      const keys = JSON.parse(secretKeysRaw);
      if (typeof keys.default === "string" && keys.default.length > 0) {
        return { key: keys.default, legacy: false };
      }
    } catch {
      throw new Error("Supabase secret-key environment variable is invalid JSON.");
    }
  }
  const legacyKey = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY") ?? "";
  if (legacyKey) return { key: legacyKey, legacy: true };
  throw new Error("No Supabase server-side secret key is configured for Edge Functions.");
}

async function sha256Hex(value: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", encoder.encode(value));
  return Array.from(new Uint8Array(digest)).map((byte) => byte.toString(16).padStart(2, "0")).join("");
}
function safeEqual(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}
async function dbRequest(path: string, method = "GET", body?: unknown, prefer?: string): Promise<any> {
  if (!supabaseUrl) throw new Error("SUPABASE_URL is missing in Edge Function environment.");
  const admin = getAdminApiKey();
  const headers: Record<string, string> = { apikey: admin.key, "Content-Type": "application/json" };
  if (admin.legacy) headers.Authorization = `Bearer ${admin.key}`;
  if (prefer) headers.Prefer = prefer;
  const response = await fetch(`${supabaseUrl}/rest/v1/${path}`, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
  });
  const raw = await response.text();
  let data: any = null;
  if (raw) { try { data = JSON.parse(raw); } catch { data = raw; } }
  if (!response.ok) {
    const detail = typeof data === "string" ? data : JSON.stringify(data);
    throw new Error(`Supabase request failed (${response.status}): ${detail.slice(0, 500)}`);
  }
  return data;
}
function encoded(value: string): string { return encodeURIComponent(value); }

async function authAdminRequest(path: string, method = "POST", body?: unknown): Promise<any> {
  const admin = getAdminApiKey();
  const response = await fetch(`${supabaseUrl}/auth/v1/${path}`, {
    method,
    headers: { apikey: admin.key, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const raw = await response.text();
  let data: any = null;
  if (raw) { try { data = JSON.parse(raw); } catch { data = raw; } }
  if (!response.ok) {
    const detail = typeof data === "string" ? data : JSON.stringify(data);
    throw new Error(`Supabase Auth request failed (${response.status}): ${detail.slice(0, 400)}`);
  }
  return data;
}

function randomHex(bytes = 16): string {
  const values = crypto.getRandomValues(new Uint8Array(bytes));
  return Array.from(values).map((value) => value.toString(16).padStart(2, "0")).join("");
}

function makeBusinessSlug(name: string): string {
  const base = name.normalize("NFKD").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 20) || "business";
  return `${base}-${randomHex(4)}`;
}

function addUtcMonths(date: Date, months: number): Date {
  const result = new Date(date.getTime());
  const day = result.getUTCDate();
  result.setUTCDate(1);
  result.setUTCMonth(result.getUTCMonth() + months);
  const lastDay = new Date(Date.UTC(result.getUTCFullYear(), result.getUTCMonth() + 1, 0)).getUTCDate();
  result.setUTCDate(Math.min(day, lastDay));
  return result;
}

async function redeemOwnerCode(rawCode: string): Promise<any> {
  const code = String(rawCode ?? "").trim().toUpperCase();
  if (!/^[A-HJ-NP-Z2-9]{12}$/.test(code)) throw new ApiConflict("invalid_or_expired_code");
  const codeHash = await sha256Hex(code);
  const nowDate = new Date();
  const now = nowDate.toISOString();
  const claimed = await dbRequest(
    `telegram_owner_codes?code_hash=eq.${encoded(codeHash)}&used_at=is.null&expires_at=gt.${encoded(now)}&select=*`,
    "PATCH",
    { used_at: now },
    "return=representation",
  );
  if (!Array.isArray(claimed) || claimed.length !== 1) throw new ApiConflict("invalid_or_expired_code");
  const onboarding = claimed[0];
  const telegramUserId = Number(onboarding.telegram_user_id);
  const telegramChatId = Number(onboarding.telegram_chat_id);
  const name = String(onboarding.business_name ?? "").trim().slice(0, 120);
  const paymentOrderId = String(onboarding.payment_order_id ?? "");
  const planCode = String(onboarding.plan_code ?? "");
  const planMonths: Record<string, number> = { month_1: 1, month_3: 3, year_1: 12 };
  if (!Number.isSafeInteger(telegramUserId) || !Number.isSafeInteger(telegramChatId) || name.length < 2 ||
      !paymentOrderId || !planMonths[planCode]) {
    throw new ApiConflict("paid_activation_required");
  }

  const orderRows = await dbRequest(
    `bookingos_payment_orders?id=eq.${encoded(paymentOrderId)}&telegram_user_id=eq.${telegramUserId}&status=eq.approved&activated_at=is.null&select=*`,
  );
  const paymentOrder = Array.isArray(orderRows) ? orderRows[0] : null;
  if (!paymentOrder || paymentOrder.plan_code !== planCode) throw new ApiConflict("paid_activation_required");
  if (paymentOrder.business_id) {
    try {
      const business = await getBusiness(String(paymentOrder.business_id));
      if (!business) throw new ApiConflict("renewal_business_missing");
      const ownerTelegramId = Number(business.license_telegram_user_id ?? business.owner_chat_id);
      if (ownerTelegramId !== telegramUserId) throw new ApiConflict("renewal_business_mismatch");
      const renewedRows = await dbRequest("rpc/activate_bookingos_renewal", "POST", {
        p_payment_order_id: paymentOrderId,
        p_telegram_user_id: telegramUserId,
        p_plan_code: planCode,
      });
      const renewed = renewedRows ?? {};
      return {
        renewal: true,
        business: {
          id: String(renewed.business_id ?? business.id),
          name: String(renewed.business_name ?? business.name),
          public_slug: String(renewed.public_slug ?? business.public_slug),
          timezone: String(renewed.timezone ?? business.timezone),
          license_expires_at: renewed.license_expires_at,
        },
        telegram_chat_id: telegramChatId,
        telegram_user_id: telegramUserId,
        license_plan: planCode,
        license_expires_at: renewed.license_expires_at,
      };
    } catch (error) {
      try {
        await dbRequest(`telegram_owner_codes?id=eq.${encoded(String(onboarding.id))}`, "PATCH", { used_at: null }, "return=minimal");
      } catch { /* retain renewal error */ }
      throw error;
    }
  }

  const existingMembers = await dbRequest(
    `business_members?telegram_user_id=eq.${telegramUserId}&select=business_id&limit=1`,
  );
  const existingBusinesses = await dbRequest(
    `businesses?license_telegram_user_id=eq.${telegramUserId}&select=id&limit=1`,
  );
  if ((Array.isArray(existingMembers) && existingMembers.length) ||
      (Array.isArray(existingBusinesses) && existingBusinesses.length)) {
    throw new ApiConflict("business_already_exists");
  }

  const authEmail = `tg-${telegramUserId}-${randomHex(8)}@owners.bookingos.invalid`;
  const authPassword = `${randomHex(24)}aA1!`;
  let authUserId: string | null = null;
  let businessId: string | null = null;
  try {
    const createdUser = await authAdminRequest("admin/users", "POST", {
      email: authEmail,
      password: authPassword,
      email_confirm: true,
      user_metadata: {
        login_provider: "telegram",
        telegram_user_id: String(telegramUserId),
        telegram_username: onboarding.telegram_username ?? null,
      },
    });
    const authUser = createdUser?.user ?? createdUser;
    authUserId = String(authUser?.id ?? "");
    if (!authUserId) throw new Error("auth_user_creation_failed");

    businessId = crypto.randomUUID();
    const publicSlug = makeBusinessSlug(name);
    const licenseExpiresAt = addUtcMonths(nowDate, planMonths[planCode]).toISOString();
    const business = {
      id: businessId,
      name,
      welcome_text: String(paymentOrder.account_type ?? "business") === "seller"
        ? "Посмотрите каталог товаров и отправьте заявку на бронь или заказ. Мы свяжемся с вами для подтверждения."
        : "Выберите услугу, дату и удобное время — мы будем рады вас видеть.",
      timezone: "Europe/Berlin",
      open_days: [1, 2, 3, 4, 5, 6],
      time_slots: ["10:00", "11:00", "12:00", "14:00", "15:00", "16:00"],
      days_ahead: 60,
      owner_chat_id: telegramChatId,
      public_slug: publicSlug,
      license_status: "active",
      account_type: String(paymentOrder.account_type ?? "business"),
      license_plan: planCode,
      license_started_at: now,
      license_expires_at: licenseExpiresAt,
      license_telegram_user_id: telegramUserId,
    };
    await dbRequest("businesses", "POST", business, "return=representation");
    await dbRequest("business_members", "POST", {
      business_id: businessId,
      user_id: authUserId,
      role: "owner",
      telegram_user_id: telegramUserId,
      telegram_username: onboarding.telegram_username ?? null,
      notify_bookings: true,
    }, "return=representation");
    await dbRequest("telegram_chat_contexts?on_conflict=chat_id", "POST", {
      chat_id: telegramChatId,
      business_id: businessId,
      updated_at: now,
    }, "resolution=merge-duplicates,return=representation");
    await dbRequest(
      `bookingos_payment_orders?id=eq.${encoded(paymentOrderId)}&telegram_user_id=eq.${telegramUserId}&status=eq.approved&activated_at=is.null`,
      "PATCH",
      { status: "activated", activated_at: now, business_id: businessId },
      "return=minimal",
    );

    return {
      auth_email: authEmail,
      auth_password: authPassword,
      business: { id: businessId, name, public_slug: publicSlug, timezone: business.timezone, license_expires_at: licenseExpiresAt },
      telegram_chat_id: telegramChatId,
      telegram_user_id: telegramUserId,
      license_plan: planCode,
      license_expires_at: licenseExpiresAt,
    };
  } catch (error) {
    if (businessId) {
      try { await dbRequest(`businesses?id=eq.${encoded(businessId)}`, "DELETE"); } catch { /* best-effort cleanup */ }
    }
    if (authUserId) {
      try { await authAdminRequest(`admin/users/${encoded(authUserId)}`, "DELETE"); } catch { /* best-effort cleanup */ }
    }
    try {
      await dbRequest(`telegram_owner_codes?id=eq.${encoded(String(onboarding.id))}`, "PATCH", { used_at: null }, "return=minimal");
    } catch { /* keep the original failure as the useful error */ }
    throw error;
  }
}

async function getBusiness(id: string): Promise<any> {
  const rows = await dbRequest(`businesses?id=eq.${encoded(id)}&select=*`);
  return Array.isArray(rows) ? rows[0] ?? null : null;
}

async function getOwnerBusinessByTelegram(telegramUserId: number): Promise<any> {
  let rows = await dbRequest(
    `businesses?license_telegram_user_id=eq.${telegramUserId}&select=*&limit=1`,
  );
  if (Array.isArray(rows) && rows.length) return rows[0];

  rows = await dbRequest(
    `businesses?owner_chat_id=eq.${telegramUserId}&select=*&limit=1`,
  );
  if (Array.isArray(rows) && rows.length) return rows[0];

  const members = await dbRequest(
    `business_members?telegram_user_id=eq.${telegramUserId}&role=eq.owner&select=business_id&limit=1`,
  );
  const member = Array.isArray(members) ? members[0] : null;
  if (member?.business_id) return await getBusiness(String(member.business_id));
  return null;
}

async function getBusinessBySlug(slug: string): Promise<any> {
  const rows = await dbRequest(`businesses?public_slug=eq.${encoded(slug)}&select=*`);
  const business = Array.isArray(rows) ? rows[0] ?? null : null;
  return business && isLicenseActive(business) ? business : null;
}
function isLicenseActive(business: any): boolean {
  if (!business) return false;
  if (business.license_status && business.license_status !== "active") return false;
  if (business.license_expires_at && new Date(business.license_expires_at).getTime() <= Date.now()) return false;
  return true;
}
async function requireActiveBusiness(id: string): Promise<any> {
  const business = await getBusiness(id);
  if (!isLicenseActive(business)) throw new ApiConflict("business_license_inactive");
  return business;
}
class ApiConflict extends Error {
  code: string;
  constructor(code: string) { super(code); this.code = code; }
}

async function handleAction(body: Record<string, any>): Promise<any> {
  const action = String(body.action ?? "");
  const businessId = String(body.business_id ?? "").trim();
  if (["bootstrap", "get_business", "services", "save_session", "booked_times", "create_booking", "claim_owner", "set_chat_context", "notification_chat_ids", "create_seller_order", "get_business_bot_status", "record_business_bot_chat", "send_business_bot_message"].includes(action)) {
    if (!businessId || businessId.length > 80) throw new Error("invalid_business_id");
  }

  switch (action) {
    case "create_payment_order": {
      const telegramUserId = Number(body.telegram_user_id);
      const chatId = Number(body.chat_id);
      const planCode = String(body.plan_code ?? "");
      let accountType = String(body.account_type ?? "business");
      const businessName = String(body.business_name ?? "").trim().slice(0, 120);
      const firstName = String(body.telegram_first_name ?? "").trim().slice(0, 128);
      const lastName = String(body.telegram_last_name ?? "").trim().slice(0, 128);
      const plans: Record<string, number> = { month_1: 1999, month_3: 2690, year_1: 5000 };
      if (!Number.isSafeInteger(telegramUserId) || !Number.isSafeInteger(chatId) ||
          !plans[planCode] || businessName.length < 2 ||
          !["seller", "business"].includes(accountType)) throw new Error("invalid_license_application");
      const ownerBusiness = await getOwnerBusinessByTelegram(telegramUserId);
      if (ownerBusiness) {
        const ownerTelegramId = Number(ownerBusiness.license_telegram_user_id ?? ownerBusiness.owner_chat_id);
        if (ownerTelegramId !== telegramUserId) throw new ApiConflict("business_already_exists");
        accountType = String(ownerBusiness.account_type ?? "business");
      }
      const now = new Date().toISOString();
      const pendingOrders = await dbRequest(
        `bookingos_payment_orders?telegram_user_id=eq.${telegramUserId}&status=eq.pending&expires_at=gt.${encoded(now)}&select=id&limit=1`,
      );
      if (Array.isArray(pendingOrders) && pendingOrders.length) throw new ApiConflict("application_already_pending");
      const approvedOrders = await dbRequest(
        `bookingos_payment_orders?telegram_user_id=eq.${telegramUserId}&status=eq.approved&activated_at=is.null&select=id&limit=1`,
      );
      if (Array.isArray(approvedOrders) && approvedOrders.length) throw new ApiConflict("application_already_approved");
      const rows = await dbRequest("bookingos_payment_orders", "POST", {
        telegram_user_id: telegramUserId, telegram_chat_id: chatId,
        telegram_username: body.telegram_username ? String(body.telegram_username).slice(0, 64) : null,
        telegram_first_name: firstName || null, telegram_last_name: lastName || null,
        business_name: ownerBusiness ? String(ownerBusiness.name ?? businessName).slice(0, 120) : businessName,
        business_id: ownerBusiness ? String(ownerBusiness.id) : null,
        account_type: accountType,
        plan_code: planCode, amount_rub: plans[planCode], status: "pending",
        created_at: now, expires_at: new Date(Date.now() + 24 * 60 * 60 * 1000).toISOString(),
      }, "return=representation");
      return Array.isArray(rows) ? rows[0] ?? null : rows;
    }

    case "get_pending_payment_order": {
      const telegramUserId = Number(body.telegram_user_id);
      if (!Number.isSafeInteger(telegramUserId)) throw new Error("invalid_telegram_identity");
      const pending = await dbRequest(
        `bookingos_payment_orders?telegram_user_id=eq.${telegramUserId}&status=eq.pending&expires_at=gt.${encoded(new Date().toISOString())}&select=*&order=created_at.desc&limit=1`,
      );
      if (Array.isArray(pending) && pending.length) return pending[0];
      const approved = await dbRequest(
        `bookingos_payment_orders?telegram_user_id=eq.${telegramUserId}&status=eq.approved&activated_at=is.null&owner_code_issued_at=is.null&select=*&order=created_at.desc&limit=1`,
      );
      return Array.isArray(approved) ? approved[0] ?? null : null;
    }

    case "get_approved_payment_order": {
      const telegramUserId = Number(body.telegram_user_id);
      if (!Number.isSafeInteger(telegramUserId)) throw new Error("invalid_telegram_identity");
      const rows = await dbRequest(
        `bookingos_payment_orders?telegram_user_id=eq.${telegramUserId}&status=eq.approved&activated_at=is.null&select=*&order=created_at.desc&limit=1`,
      );
      return Array.isArray(rows) ? rows[0] ?? null : null;
    }

    case "submit_payment_receipt": {
      const telegramUserId = Number(body.telegram_user_id);
      const orderId = String(body.payment_order_id ?? "");
      const receiptId = String(body.receipt_file_unique_id ?? "");
      if (!Number.isSafeInteger(telegramUserId) || !/^[0-9a-f-]{36}$/i.test(orderId) ||
          !receiptId || receiptId.length > 256) {
        throw new Error("invalid_receipt_submission");
      }
      const now = new Date().toISOString();
      const duplicate = await dbRequest(
        `bookingos_payment_orders?receipt_file_unique_id=eq.${encoded(receiptId)}&id=neq.${encoded(orderId)}&select=id`,
      );
      if (Array.isArray(duplicate) && duplicate.length) {
        throw new ApiConflict("receipt_already_used");
      }
      const rows = await dbRequest(
        `bookingos_payment_orders?id=eq.${encoded(orderId)}&telegram_user_id=eq.${telegramUserId}&status=eq.pending&expires_at=gt.${encoded(now)}&select=id`,
      );
      if (!Array.isArray(rows) || rows.length !== 1) throw new ApiConflict("payment_order_not_found");
      const updated = await dbRequest(
        `bookingos_payment_orders?id=eq.${encoded(orderId)}&telegram_user_id=eq.${telegramUserId}&status=eq.pending&expires_at=gt.${encoded(now)}`,
        "PATCH",
        { receipt_file_unique_id: receiptId },
        "return=representation",
      );
      if (!Array.isArray(updated) || updated.length !== 1) throw new ApiConflict("payment_order_not_found");
      return updated[0];
    }

    case "approve_payment_order": {
      const telegramUserId = Number(body.telegram_user_id);
      const orderId = String(body.payment_order_id ?? "");
      const receiptId = String(body.receipt_file_unique_id ?? "");
      const receiptHash = String(body.receipt_sha256 ?? "");
      const amount = Number(body.receipt_amount);
      const recipientLast4 = String(body.recipient_last4 ?? "");
      if (!Number.isSafeInteger(telegramUserId) || !orderId || !receiptId ||
          !/^[a-f0-9]{64}$/.test(receiptHash) || !Number.isSafeInteger(amount) || !/^\d{4}$/.test(recipientLast4)) {
        throw new Error("invalid_receipt_verification");
      }
      const duplicate = await dbRequest(
        `bookingos_payment_orders?receipt_file_unique_id=eq.${encoded(receiptId)}&id=neq.${encoded(orderId)}&select=id`,
      );
      const duplicateHash = await dbRequest(
        `bookingos_payment_orders?receipt_sha256=eq.${encoded(receiptHash)}&id=neq.${encoded(orderId)}&select=id`,
      );
      if ((Array.isArray(duplicate) && duplicate.length) || (Array.isArray(duplicateHash) && duplicateHash.length)) {
        throw new ApiConflict("receipt_already_used");
      }
      const now = new Date().toISOString();
      const rows = await dbRequest(
        `bookingos_payment_orders?id=eq.${encoded(orderId)}&telegram_user_id=eq.${telegramUserId}&status=eq.pending&expires_at=gt.${encoded(now)}&select=id,amount_rub`,
      );
      if (!Array.isArray(rows) || rows.length !== 1) throw new ApiConflict("payment_order_not_found");
      if (Number(rows[0].amount_rub) !== amount) throw new ApiConflict("receipt_amount_mismatch");
      const updated = await dbRequest(
        `bookingos_payment_orders?id=eq.${encoded(orderId)}&telegram_user_id=eq.${telegramUserId}&status=eq.pending&expires_at=gt.${encoded(now)}`,
        "PATCH",
        {
          status: "approved",
          receipt_file_unique_id: receiptId,
          receipt_sha256: receiptHash,
          receipt_amount: amount,
          recipient_last4: recipientLast4,
          approved_at: now,
        },
        "return=representation",
      );
      if (!Array.isArray(updated) || updated.length !== 1) throw new ApiConflict("payment_order_not_found");
      return updated[0];
    }

    case "mark_application_notified": {
      const orderId=String(body.payment_order_id ?? ""), managerId=Number(body.manager_telegram_user_id);
      if (!/^[0-9a-f-]{36}$/i.test(orderId)||!Number.isSafeInteger(managerId)) throw new Error("invalid_application_notification");
      const updated=await dbRequest(`bookingos_payment_orders?id=eq.${encoded(orderId)}&status=eq.pending`,"PATCH",
        {manager_notified_at:new Date().toISOString()},"return=representation");
      if(!Array.isArray(updated)||updated.length!==1)throw new ApiConflict("application_not_pending");
      return updated[0];
    }
    case "manager_approve_payment_order": {
      const orderId=String(body.payment_order_id ?? ""),managerId=Number(body.manager_telegram_user_id);
      if(!/^[0-9a-f-]{36}$/i.test(orderId)||!Number.isSafeInteger(managerId))throw new Error("invalid_application_decision");
      const now=new Date().toISOString();
      const pending=await dbRequest(`bookingos_payment_orders?id=eq.${encoded(orderId)}&status=eq.pending&expires_at=gt.${encoded(now)}&select=*`);
      if(!Array.isArray(pending)||pending.length!==1){
        const approved=await dbRequest(`bookingos_payment_orders?id=eq.${encoded(orderId)}&status=eq.approved&activated_at=is.null&select=*`);
        if(Array.isArray(approved)&&approved.length===1)return approved[0];
        throw new ApiConflict("application_not_pending_or_expired");
      }
      const updated=await dbRequest(`bookingos_payment_orders?id=eq.${encoded(orderId)}&status=eq.pending&expires_at=gt.${encoded(now)}`,
        "PATCH",{status:"approved",approved_at:now,manager_decided_by:managerId},"return=representation");
      if(!Array.isArray(updated)||updated.length!==1)throw new ApiConflict("application_not_pending_or_expired");
      return updated[0];
    }
    case "manager_reject_payment_order": {
      const orderId=String(body.payment_order_id ?? ""),managerId=Number(body.manager_telegram_user_id);
      if(!/^[0-9a-f-]{36}$/i.test(orderId)||!Number.isSafeInteger(managerId))throw new Error("invalid_application_decision");
      const now=new Date().toISOString();
      const updated=await dbRequest(`bookingos_payment_orders?id=eq.${encoded(orderId)}&status=eq.pending&expires_at=gt.${encoded(now)}`,
        "PATCH",{status:"rejected",manager_decided_by:managerId},"return=representation");
      if(!Array.isArray(updated)||updated.length!==1)throw new ApiConflict("application_not_pending_or_expired");
      return updated[0];
    }

    case "check_business_for_telegram": {
      const telegramUserId = Number(body.telegram_user_id);
      if (!Number.isSafeInteger(telegramUserId)) throw new Error("invalid_telegram_identity");
      const business = await getOwnerBusinessByTelegram(telegramUserId);
      return business
        ? { exists: true, business_id: business.id, business }
        : { exists: false };
    }

    case "start_owner_draft": {
      const telegramUserId = Number(body.telegram_user_id);
      const chatId = Number(body.chat_id);
      if (!Number.isSafeInteger(telegramUserId) || !Number.isSafeInteger(chatId)) throw new Error("invalid_telegram_identity");
      return await dbRequest(
        "telegram_onboarding_drafts?on_conflict=telegram_user_id",
        "POST",
        {
          telegram_user_id: telegramUserId,
          chat_id: chatId,
          telegram_username: body.telegram_username ? String(body.telegram_username).slice(0, 64) : null,
          created_at: new Date().toISOString(),
          expires_at: new Date(Date.now() + 20 * 60 * 1000).toISOString(),
        },
        "resolution=merge-duplicates,return=representation",
      );
    }

    case "get_owner_draft": {
      const telegramUserId = Number(body.telegram_user_id);
      if (!Number.isSafeInteger(telegramUserId)) throw new Error("invalid_telegram_identity");
      const rows = await dbRequest(
        `telegram_onboarding_drafts?telegram_user_id=eq.${telegramUserId}&expires_at=gt.${encoded(new Date().toISOString())}&select=*`,
      );
      return Array.isArray(rows) ? rows[0] ?? null : null;
    }

    case "cancel_owner_draft": {
      const telegramUserId = Number(body.telegram_user_id);
      if (!Number.isSafeInteger(telegramUserId)) throw new Error("invalid_telegram_identity");
      await dbRequest(`telegram_onboarding_drafts?telegram_user_id=eq.${telegramUserId}`, "DELETE");
      return { cancelled: true };
    }

    case "create_owner_code": {
      const telegramUserId=Number(body.telegram_user_id);
      const paymentOrderId=String(body.payment_order_id ?? "");
      const planCode=String(body.plan_code ?? "");
      const codeHash=String(body.code_hash ?? "").trim().toLowerCase();
      if(!Number.isSafeInteger(telegramUserId)||!/^[a-f0-9]{64}$/.test(codeHash)||!paymentOrderId){
        throw new ApiConflict("paid_activation_required");
      }
      const orders=await dbRequest(
        `bookingos_payment_orders?id=eq.${encoded(paymentOrderId)}&telegram_user_id=eq.${telegramUserId}&status=eq.approved&activated_at=is.null&select=*`,
      );
      const order=Array.isArray(orders)?orders[0]:null;
      const name=String(body.business_name ?? order?.business_name ?? "").trim().slice(0,120);
      const chatId=Number(order?.telegram_chat_id);
      const username=order?.telegram_username?String(order.telegram_username).slice(0,64):null;
      if(!order||order.plan_code!==planCode||!Number.isSafeInteger(chatId)||name.length<2){
        throw new ApiConflict("paid_activation_required");
      }
      await dbRequest(`telegram_owner_codes?telegram_user_id=eq.${telegramUserId}&used_at=is.null`,"DELETE");
      const expiresAt=new Date(Date.now()+10*60*1000).toISOString();
      await dbRequest("telegram_owner_codes","POST",{
        code_hash:codeHash,telegram_user_id:telegramUserId,telegram_chat_id:chatId,
        telegram_username:username,business_name:name,payment_order_id:paymentOrderId,
        plan_code:planCode,expires_at:expiresAt,
      },"return=representation");
      await dbRequest(`bookingos_payment_orders?id=eq.${encoded(paymentOrderId)}&telegram_user_id=eq.${telegramUserId}&status=eq.approved&activated_at=is.null`,
        "PATCH",{owner_code_issued_at:new Date().toISOString()},"return=minimal");
      await dbRequest(`telegram_onboarding_drafts?telegram_user_id=eq.${telegramUserId}`,"DELETE");
      return {business_name:name,expires_at:expiresAt,chat_id:chatId,plan_code:planCode};
    }

    case "redeem_owner_code": {
      return await redeemOwnerCode(String(body.code ?? ""));
    }
    case "bootstrap": {
      const business: Record<string, unknown> = {
        id: businessId,
        name: String(body.name ?? "Telegram Business Assistant").slice(0, 120),
        welcome_text: String(body.welcome_text ?? "").slice(0, 1500),
        timezone: String(body.timezone ?? "Europe/Berlin").slice(0, 80),
        open_days: body.open_days,
        time_slots: body.time_slots,
        days_ahead: body.days_ahead,
      };
      if (body.owner_chat_id !== null && body.owner_chat_id !== undefined) business.owner_chat_id = Number(body.owner_chat_id);
      await dbRequest("businesses?on_conflict=id", "POST", business, "resolution=merge-duplicates,return=representation");
      await dbRequest(`services?business_id=eq.${encoded(businessId)}`, "PATCH", { is_active: false }, "return=minimal");
      const services = Array.isArray(body.services) ? body.services.slice(0, 20) : [];
      if (services.length) {
        const rows = services.map((service: any, index: number) => ({
          business_id: businessId,
          name: String(service.name ?? "").slice(0, 120),
          duration_minutes: Math.max(5, Math.min(Number(service.duration_minutes) || 60, 1440)),
          sort_order: index,
          is_active: true,
        })).filter((service: any) => service.name.length > 0);
        if (rows.length) await dbRequest("services?on_conflict=business_id,name", "POST", rows, "resolution=merge-duplicates,return=representation");
      }
      return await getBusiness(businessId);
    }
    case "get_business":
      return await getBusiness(businessId);

    case "get_business_by_slug":
      return await getBusinessBySlug(String(body.public_slug ?? "").trim());

    case "public_shop": {
      const slug = String(body.public_slug ?? "").trim().toLowerCase();
      if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(slug) || slug.length > 80) {
        throw new Error("invalid_public_slug");
      }
      const business = await getBusinessBySlug(slug);
      if (!business || business.account_type !== "seller") throw new ApiConflict("shop_not_found");
      const listings = await dbRequest(
        `listings?business_id=eq.${encoded(String(business.id))}&is_active=eq.true&select=id,title,description,price,stock,image_url,created_at&order=sort_order.asc,created_at.desc`,
      );
      return {
        business: {
          id: String(business.id),
          name: String(business.name ?? "Магазин"),
          public_slug: String(business.public_slug ?? slug),
          welcome_text: String(business.welcome_text ?? ""),
        },
        listings: Array.isArray(listings) ? listings : [],
      };
    }

    case "get_business_bot_by_slug": {
      const slug = String(body.public_slug ?? "").trim().toLowerCase();
      if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(slug) || slug.length > 80) {
        throw new Error("invalid_public_slug");
      }
      const business = await getBusinessBySlug(slug);
      if (!business) return null;
      const rows = await dbRequest(
        `business_telegram_bots?business_id=eq.${encoded(String(business.id))}&status=eq.active&select=business_id,telegram_bot_id,bot_username,bot_name,owner_telegram_id,owner_chat_id,token_secret_id,webhook_secret_hash,status`,
      );
      const bot = Array.isArray(rows) ? rows[0] : null;
      if (!bot) return null;
      const tokenRows = await dbRequest("rpc/read_business_bot_secret", "POST", {
        p_secret_id: bot.token_secret_id,
      });
      const token = typeof tokenRows === "string" ? tokenRows : (tokenRows?.[0] ?? tokenRows)?.read_business_bot_secret;
      if (!token || typeof token !== "string") throw new Error("business_bot_secret_unavailable");
      return {
        business_id: String(business.id),
        public_slug: String(business.public_slug),
        business_name: String(business.name ?? ""),
        account_type: String(business.account_type ?? "business"),
        owner_telegram_id: Number(bot.owner_telegram_id),
        owner_chat_id: bot.owner_chat_id ? Number(bot.owner_chat_id) : null,
        telegram_bot_id: Number(bot.telegram_bot_id),
        bot_username: String(bot.bot_username),
        bot_name: String(bot.bot_name),
        webhook_secret_hash: String(bot.webhook_secret_hash),
        token,
      };
    }

    case "get_business_bot_by_id": {
      const botId = Number(body.telegram_bot_id);
      if (!Number.isSafeInteger(botId) || botId <= 0) throw new Error("invalid_telegram_bot_id");
      const rows = await dbRequest(
        `business_telegram_bots?telegram_bot_id=eq.${botId}&status=eq.active&select=business_id,telegram_bot_id,bot_username,bot_name,owner_telegram_id,owner_chat_id,token_secret_id,webhook_secret_hash,status`,
      );
      const bot = Array.isArray(rows) ? rows[0] : null;
      if (!bot) return null;
      const business = await getBusiness(String(bot.business_id));
      if (!isLicenseActive(business)) return null;
      const tokenRows = await dbRequest("rpc/read_business_bot_secret", "POST", {
        p_secret_id: bot.token_secret_id,
      });
      const token = typeof tokenRows === "string" ? tokenRows : (tokenRows?.[0] ?? tokenRows)?.read_business_bot_secret;
      if (!token || typeof token !== "string") throw new Error("business_bot_secret_unavailable");
      return {
        business_id: String(bot.business_id),
        public_slug: String(business.public_slug),
        business_name: String(business.name ?? ""),
        account_type: String(business.account_type ?? "business"),
        owner_telegram_id: Number(bot.owner_telegram_id),
        owner_chat_id: bot.owner_chat_id ? Number(bot.owner_chat_id) : null,
        telegram_bot_id: Number(bot.telegram_bot_id),
        bot_username: String(bot.bot_username),
        bot_name: String(bot.bot_name),
        webhook_secret_hash: String(bot.webhook_secret_hash),
        token,
      };
    }

    case "store_managed_business_bot": {
      const ownerTelegramId = Number(body.owner_telegram_id);
      const botId = Number(body.telegram_bot_id);
      const botUsername = String(body.bot_username ?? "").trim().replace(/^@/, "");
      const botName = String(body.bot_name ?? "").trim().slice(0, 64);
      const botToken = String(body.bot_token ?? "").trim();
      const webhookHash = String(body.webhook_secret_hash ?? "").trim().toLowerCase();
      if (!Number.isSafeInteger(ownerTelegramId) || !Number.isSafeInteger(botId) ||
          botId <= 0 || !/^[A-Za-z0-9_]{5,32}bot$/i.test(botUsername) ||
          botName.length < 1 || botToken.length < 30 || botToken.length > 256 ||
          !/^[0-9a-f]{64}$/.test(webhookHash)) {
        throw new ApiConflict("invalid_managed_bot");
      }
      const business = await getOwnerBusinessByTelegram(ownerTelegramId);
      if (!isLicenseActive(business)) throw new ApiConflict("active_business_required");
      const businessId = String(business.id);
      const existingRows = await dbRequest(
        `business_telegram_bots?business_id=eq.${encoded(businessId)}&select=*`,
      );
      const existing = Array.isArray(existingRows) ? existingRows[0] : null;
      if (existing && Number(existing.telegram_bot_id) !== botId) {
        throw new ApiConflict("business_bot_already_connected");
      }
      let secretId = existing?.token_secret_id ? String(existing.token_secret_id) : "";
      if (secretId) {
        await dbRequest("rpc/update_business_bot_secret", "POST", {
          p_secret_id: secretId,
          p_secret: botToken,
        });
      } else {
        const createdSecret = await dbRequest("rpc/save_business_bot_secret", "POST", {
          p_secret: botToken,
          p_name: `BookingOS bot ${botUsername}`,
          p_description: `Telegram bot token for business ${businessId}`,
        });
        secretId = String(createdSecret);
        if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(secretId)) {
          throw new Error("vault_secret_creation_failed");
        }
      }
      const record = {
        business_id: businessId,
        telegram_bot_id: botId,
        bot_username: botUsername,
        bot_name: botName,
        owner_telegram_id: ownerTelegramId,
        token_secret_id: secretId,
        webhook_secret_hash: webhookHash,
        status: "active",
        updated_at: new Date().toISOString(),
      };
      if (existing) {
        await dbRequest(
          `business_telegram_bots?business_id=eq.${encoded(businessId)}`,
          "PATCH",
          record,
          "return=minimal",
        );
      } else {
        await dbRequest("business_telegram_bots", "POST", record, "return=minimal");
      }
      return {
        business_id: businessId,
        business_name: String(business.name ?? ""),
        public_slug: String(business.public_slug ?? ""),
        account_type: String(business.account_type ?? "business"),
        telegram_bot_id: botId,
        bot_username: botUsername,
        bot_name: botName,
        owner_telegram_id: ownerTelegramId,
      };
    }

    case "get_business_bot_status": {
      const rows = await dbRequest(
        `business_telegram_bots?business_id=eq.${encoded(businessId)}&select=business_id,telegram_bot_id,bot_username,bot_name,owner_telegram_id,owner_chat_id,status,created_at,last_started_at&limit=1`,
      );
      return Array.isArray(rows) ? rows[0] ?? null : null;
    }

    case "record_business_bot_chat": {
      const ownerId = Number(body.owner_telegram_id);
      const chatId = Number(body.chat_id);
      if (!Number.isSafeInteger(ownerId) || !Number.isSafeInteger(chatId)) throw new Error("invalid_bot_owner_chat");
      const rows = await dbRequest(
        `business_telegram_bots?business_id=eq.${encoded(businessId)}&owner_telegram_id=eq.${ownerId}&status=eq.active&select=business_id`,
      );
      if (!Array.isArray(rows) || rows.length !== 1) throw new ApiConflict("business_bot_owner_mismatch");
      await dbRequest(
        `business_telegram_bots?business_id=eq.${encoded(businessId)}&owner_telegram_id=eq.${ownerId}`,
        "PATCH",
        { owner_chat_id: chatId, last_started_at: new Date().toISOString(), updated_at: new Date().toISOString() },
        "return=minimal",
      );
      return { connected: true };
    }

    case "send_business_bot_message": {
      const rows = await dbRequest(
        `business_telegram_bots?business_id=eq.${encoded(businessId)}&status=eq.active&select=owner_chat_id,token_secret_id&limit=1`,
      );
      const bot = Array.isArray(rows) ? rows[0] : null;
      if (!bot?.owner_chat_id || !bot.token_secret_id) return { sent: false, reason: "owner_has_not_started_bot" };
      const tokenRows = await dbRequest("rpc/read_business_bot_secret", "POST", {
        p_secret_id: bot.token_secret_id,
      });
      const token = typeof tokenRows === "string" ? tokenRows : (tokenRows?.[0] ?? tokenRows)?.read_business_bot_secret;
      if (!token || typeof token !== "string") throw new Error("business_bot_secret_unavailable");
      const response = await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          chat_id: Number(bot.owner_chat_id),
          text: String(body.text ?? "").slice(0, 4096),
          parse_mode: body.parse_mode === "HTML" ? "HTML" : undefined,
          reply_markup: body.reply_markup ?? undefined,
        }),
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok || !result.ok) {
        console.error("Could not send business bot notification", result.description ?? response.status);
        return { sent: false, reason: "telegram_delivery_failed" };
      }
      return { sent: true };
    }

    case "create_seller_order": {
      const business = await requireActiveBusiness(businessId);
      if (business.account_type !== "seller") throw new ApiConflict("seller_unavailable");
      const listingId = String(body.listing_id ?? "");
      const quantity = Number(body.quantity);
      const customerName = String(body.customer_name ?? "").trim();
      const customerPhone = String(body.customer_phone ?? "").trim();
      const fulfillment = String(body.fulfillment_method ?? "pickup");
      const pickupDate = body.pickup_date ? String(body.pickup_date) : null;
      const pickupTime = body.pickup_time ? String(body.pickup_time) : null;
      if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(listingId) ||
          !Number.isSafeInteger(quantity) || quantity < 1 || quantity > 99 ||
          customerName.length < 2 || customerName.length > 120 ||
          customerPhone.length < 6 || customerPhone.length > 40 ||
          !["pickup", "delivery"].includes(fulfillment) ||
          (pickupDate !== null && !/^\d{4}-\d{2}-\d{2}$/.test(pickupDate)) ||
          (pickupTime !== null && !/^([01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$/.test(pickupTime))) {
        throw new Error("invalid_seller_order");
      }
      try {
        const order = await dbRequest("rpc/create_seller_order", "POST", {
          p_business_id: businessId,
          p_listing_id: listingId,
          p_quantity: quantity,
          p_customer_name: customerName,
          p_customer_phone: customerPhone,
          p_customer_username: String(body.customer_username ?? "").slice(0, 64) || null,
          p_customer_comment: String(body.customer_comment ?? "").slice(0, 1000),
          p_fulfillment_method: fulfillment,
          p_pickup_date: pickupDate,
          p_pickup_time: pickupTime,
        });
        return {
          order,
          business: {
            id: String(business.id),
            name: String(business.name ?? "Магазин"),
            owner_chat_id: business.owner_chat_id ?? null,
          },
        };
      } catch (error) {
        const message = String(error);
        if (message.includes("insufficient_stock")) throw new ApiConflict("insufficient_stock");
        if (message.includes("listing_unavailable")) throw new ApiConflict("listing_unavailable");
        if (message.includes("seller_unavailable")) throw new ApiConflict("seller_unavailable");
        throw error;
      }
    }

    case "get_chat_context": {
      const chatId = Number(body.chat_id);
      if (!Number.isSafeInteger(chatId)) throw new Error("invalid_chat_id");
      const rows = await dbRequest(`telegram_chat_contexts?chat_id=eq.${chatId}&select=chat_id,business_id,updated_at`);
      return Array.isArray(rows) ? rows[0] ?? null : null;
    }

    case "set_chat_context": {
      const chatId = Number(body.chat_id);
      if (!Number.isSafeInteger(chatId)) throw new Error("invalid_chat_id");
      return await dbRequest(
        "telegram_chat_contexts?on_conflict=chat_id", "POST",
        { chat_id: chatId, business_id: businessId, updated_at: new Date().toISOString() },
        "resolution=merge-duplicates,return=representation",
      );
    }

    case "connect_telegram": {
      const code = String(body.code ?? "").trim();
      const telegramUserId = Number(body.telegram_user_id);
      if (!code || !Number.isSafeInteger(telegramUserId)) throw new Error("invalid_link_data");
      return await dbRequest("rpc/connect_telegram_by_code", "POST", {
        p_code: code,
        p_telegram_user_id: telegramUserId,
        p_telegram_username: body.telegram_username ? String(body.telegram_username).slice(0, 64) : null,
      });
    }

    case "notification_chat_ids": {
      const rows = await dbRequest(
        `business_members?business_id=eq.${encoded(businessId)}&notify_bookings=eq.true&telegram_user_id=not.is.null&select=telegram_user_id`,
      );
      return (rows ?? []).map((row: any) => Number(row.telegram_user_id)).filter((id: number) => Number.isSafeInteger(id));
    }

    case "services":
      await requireActiveBusiness(businessId);
      return await dbRequest(`services?business_id=eq.${encoded(businessId)}&is_active=eq.true&select=id,name,duration_minutes&order=sort_order.asc,id.asc`);

    case "save_session": {
      await requireActiveBusiness(businessId);
      const row = {
        business_id: businessId,
        chat_id: Number(body.chat_id),
        service_id: Number(body.service_id),
        service_name: String(body.service_name ?? "").slice(0, 120),
      };
      return await dbRequest("bot_sessions?on_conflict=business_id,chat_id", "POST", row, "resolution=merge-duplicates,return=representation");
    }

    case "booked_times": {
      await requireActiveBusiness(businessId);
      const rows = await dbRequest(
        `bookings?business_id=eq.${encoded(businessId)}&booking_date=eq.${encoded(String(body.booking_date))}&status=eq.confirmed&select=booking_time`,
      );
      return (rows ?? []).map((row: any) => String(row.booking_time).slice(0, 5));
    }

    case "create_booking": {
      await requireActiveBusiness(businessId);
      try {
        return await dbRequest("rpc/create_booking_with_phone", "POST", {
          p_business_id: businessId,
          p_chat_id: Number(body.chat_id),
          p_customer_name: String(body.customer_name ?? "Имя не указано").slice(0, 120),
          p_username: body.username ? String(body.username).slice(0, 64) : null,
          p_customer_phone: body.customer_phone ? String(body.customer_phone).slice(0, 40) : null,
          p_booking_date: String(body.booking_date),
          p_booking_time: String(body.booking_time),
        });
      } catch (error) {
        const message = String(error);
        if (message.includes("SLOT_TAKEN")) throw new ApiConflict("slot_taken");
        if (message.includes("SESSION_MISSING")) throw new ApiConflict("session_missing");
        throw error;
      }
    }

    case "claim_owner":
      return await dbRequest("rpc/claim_business_owner", "POST", {
        p_business_id: businessId,
        p_chat_id: Number(body.chat_id),
      });

    default:
      throw new Error("unknown_action");
  }
}

Deno.serve(async (request: Request) => {
  if (request.method !== "POST") return Response.json({ ok: false, error: "method_not_allowed" }, { status: 405 });
  const contentType = (request.headers.get("content-type") ?? "").split(";")[0].trim().toLowerCase();
  if (contentType && contentType !== "application/json") {
    return Response.json({ ok: false, error: "unsupported_media_type" }, { status: 415 });
  }
  const contentLength = Number(request.headers.get("content-length") ?? "0");
  if (!Number.isFinite(contentLength) || contentLength > 65536) {
    return Response.json({ ok: false, error: "request_too_large" }, { status: 413 });
  }
  const suppliedKey = request.headers.get("x-booking-api-key") ?? "";
  if (!suppliedKey || !safeEqual(await sha256Hex(suppliedKey), EXPECTED_KEY_SHA256)) {
    return Response.json({ ok: false, error: "unauthorized" }, { status: 401 });
  }
  try {
    const rawBody = await request.text();
    if (new TextEncoder().encode(rawBody).length > 65536) {
      return Response.json({ ok: false, error: "request_too_large" }, { status: 413 });
    }
    const body = JSON.parse(rawBody);
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return Response.json({ ok: false, error: "invalid_request" }, { status: 400 });
    }
    const data = await handleAction(body);
    return Response.json({ ok: true, data });
  } catch (error) {
    if (error instanceof ApiConflict) return Response.json({ ok: false, error: error.code }, { status: 409 });
    console.error("booking-api request failed", error instanceof Error ? error.message : "unknown error");
    return Response.json({ ok: false, error: "internal_error" }, { status: 500 });
  }
});
