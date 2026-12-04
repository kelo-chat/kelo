package chat.kelo.app.approval

import chat.kelo.app.chat.ChatError
import chat.kelo.app.core.ApiError
import chat.kelo.app.core.KeloApi
import chat.kelo.app.res.Res
import chat.kelo.app.res.*
import chat.kelo.app.ui.text.loadString
import kotlin.coroutines.cancellation.CancellationException
import kotlin.coroutines.resume
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.suspendCancellableCoroutine
import org.jetbrains.compose.resources.StringResource
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put

/**
 * Signed payment approvals (docs/approval-signing.md, docs/security/e2e-and-phone-key.md part 6). The phone signs the Allow of a
 * payment card with its approval key (ES256, in the hardware keystore, behind fingerprint or face). Desktop has no key: it sends
 * no signature and the server answers 403 signature_required.
 */
const val APPROVAL_ALG = "ES256"

/** What the phone's approval key gave back for one signature. */
sealed interface ApprovalSigned {
    /** [sig]: base64 DER ECDSA P-256 over SHA-256 of the message */
    data class Ok(val sig: String) : ApprovalSigned
    /** The owner backed out of the check */
    data object Cancelled : ApprovalSigned
    /** The phone has no screen lock, so no key can ask for the check */
    data object NoLock : ApprovalSigned
    /** This phone has no usable approval key */
    data object KeyLost : ApprovalSigned
    data class Failed(val message: String) : ApprovalSigned
}

/**
 * This phone's approval key and the owner's check that comes with each signature. [None]: the device holds no key (the desktop):
 * the approval is sent without a signature.
 */
interface ApprovalSigner {
    /** This device can sign at all. */
    val available: Boolean

    /** SPKI DER, base64, of this phone's approval key (made on first use), or null when there is none. */
    fun publicKey(): String?

    /** Whether [publicKey] was already registered with the server at [serverUrl] from this phone. */
    fun registered(serverUrl: String, publicKey: String): Boolean = false

    /** Remembers that [publicKey] is registered with [serverUrl]. */
    fun markRegistered(serverUrl: String, publicKey: String) {}

    /** The owner's check, then one signature over [message] with the approval key. [onDone] is called exactly once. */
    fun sign(message: ByteArray, title: String, subtitle: String, onDone: (ApprovalSigned) -> Unit) = onDone(ApprovalSigned.KeyLost)

    companion object {
        val None: ApprovalSigner = object : ApprovalSigner {
            override val available = false
            override fun publicKey(): String? = null
        }
    }
}

/** The bytes the phone signs, and whether the server checks a signature for an approval. */
object ApprovalSignRules {
    const val MESSAGE_PREFIX = "kelo-approval v1\n"
    const val MESSAGE_PREFIX_V2 = "kelo-approval v2\n"
    const val CARD_PREFIX = "kelo-card v1\n"
    const val SIG_V2 = 2
    private const val MAX_CARD_INT = 9007199254740992L   // 2^53
    const val SIGNATURE_REQUIRED = "signature_required"
    const val BAD_SIGNATURE = "bad_signature"

    /** UTF-8 of "kelo-approval v1\n" + approval_id + "\n" + ("approve" | "deny") + "\n" + issued_at (server: approval_sign.approval_message). */
    fun message(approvalId: String, approve: Boolean, issuedAt: Long): ByteArray =
        "$MESSAGE_PREFIX$approvalId\n${if (approve) "approve" else "deny"}\n$issuedAt".toByteArray(Charsets.UTF_8)

    /** UTF-8 of "kelo-approval v2\n" + approval_id + "\n" + ("approve" | "deny") + "\n" + issued_at + "\n" + card_hash (approval_sign.approval_message_v2). */
    fun messageV2(approvalId: String, approve: Boolean, issuedAt: Long, cardHash: String): ByteArray =
        "$MESSAGE_PREFIX_V2$approvalId\n${if (approve) "approve" else "deny"}\n$issuedAt\n$cardHash".toByteArray(Charsets.UTF_8)

    /** 2 only when the card says `"sig_v": 2` (a payment card of a server that checks the card hash), else 1. */
    fun sigVersion(event: JsonObject): Int = if (cardText(event["sig_v"]) == "2") SIG_V2 else 1

    /** approval_sign.card_text: a string as it is, an integral number below 2^53 as its digits, anything else "". */
    fun cardText(e: JsonElement?): String {
        val p = e as? JsonPrimitive ?: return ""
        if (p.isString) return p.content
        val c = p.content
        if (c == "true" || c == "false" || c == "null") return ""
        c.toLongOrNull()?.let { return if (kotlin.math.abs(it) < MAX_CARD_INT) it.toString() else "" }
        val d = c.toDoubleOrNull() ?: return ""
        if (d.isNaN() || d.isInfinite() || d != kotlin.math.floor(d) || kotlin.math.abs(d) >= MAX_CARD_INT.toDouble()) return ""
        return d.toLong().toString()
    }

    private fun obj(e: JsonElement?): JsonObject = e as? JsonObject ?: JsonObject(emptyMap())
    private fun arr(e: JsonElement?): JsonArray = e as? JsonArray ?: JsonArray(emptyList())

    /** approval_sign.card_bytes: the fields the card draws, each as key, byte length, value (docs/approval-signing.md). Computed from the raw event. */
    fun cardBytes(event: JsonObject): ByteArray {
        val out = java.io.ByteArrayOutputStream()
        out.write(CARD_PREFIX.toByteArray(Charsets.UTF_8))
        fun put(key: String, value: String) {
            if (!wellFormed(value)) throw UnhashableCard(key)   // never cleaned up into '?': refused
            val raw = value.toByteArray(Charsets.UTF_8)
            out.write("$key\n${raw.size}\n".toByteArray(Charsets.UTF_8)); out.write(raw); out.write('\n'.code)
        }
        fun text(key: String, e: JsonElement?) = put(key, cardText(e))
        for (k in listOf("name", "site", "detail")) text(k, event[k])
        val lines = arr(event["lines"])
        put("lines", lines.size.toString())
        lines.forEachIndexed { i, l -> text("lines.$i.label", obj(l)["label"]); text("lines.$i.value", obj(l)["value"]) }
        val p = obj(event["payment"])
        for (k in listOf("site", "summary", "amount_text", "currency", "coupon")) text("payment.$k", p[k])
        val items = arr(p["items"])
        put("payment.items", items.size.toString())
        items.forEachIndexed { i, item ->
            val it = obj(item)
            text("payment.items.$i.name", it["name"])
            val options = arr(it["options"])
            put("payment.items.$i.options", options.size.toString())
            options.forEachIndexed { j, o -> text("payment.items.$i.options.$j", o) }
            text("payment.items.$i.quantity", it["quantity"])
            text("payment.items.$i.price_text", it["price_text"])
        }
        val s = obj(p["shipping"])
        for (k in listOf("label", "name", "phone", "formatted")) text("payment.shipping.$k", s[k])
        text("payment.order.what", obj(p["order"])["what"])
        val c = obj(event["card"])
        for (k in listOf("label", "brand", "last4")) text("card.$k", c[k])
        return out.toByteArray()
    }

    fun cardHash(event: JsonObject): String =
        java.security.MessageDigest.getInstance("SHA-256").digest(cardBytes(event)).joinToString("") { "%02x".format(it) }

    /** The card hash, or "" when the card holds a value the hash cannot take: such a card is never signed (signPaymentAllow refuses it). */
    fun cardHashOrEmpty(event: JsonObject): String = try { cardHash(event) } catch (e: UnhashableCard) { "" }

    /** True when every character is part of a valid UTF-16 pair (an unpaired surrogate has no UTF-8 bytes: the server refuses such a card). */
    fun wellFormed(s: String): Boolean {
        var i = 0
        while (i < s.length) {
            val c = s[i]
            if (c.isHighSurrogate()) {
                if (i + 1 < s.length && s[i + 1].isLowSurrogate()) { i += 2; continue }
                return false
            }
            if (c.isLowSurrogate()) return false
            i++
        }
        return true
    }

    /**
     * The server's approval_sign.is_payment on the approval_request event: `bool(event.get("payment"))`, or the purchase card
     * (name confirm_purchase), or a browser click judged to be the paying one (commit "pay"). Python truthiness is mirrored.
     */
    fun isPayment(event: JsonObject): Boolean =
        truthy(event["payment"]) || str(event["name"]) == "confirm_purchase" || str(event["commit"]) == "pay"

    private fun str(e: JsonElement?): String? = (e as? JsonPrimitive)?.takeIf { it.isString }?.content

    private fun truthy(e: JsonElement?): Boolean = when (e) {
        null, JsonNull -> false
        is JsonObject -> e.isNotEmpty()
        is JsonArray -> e.isNotEmpty()
        is JsonPrimitive -> when {
            e.isString -> e.content.isNotEmpty()
            e.content == "true" -> true
            e.content == "false" -> false
            else -> e.content.toDoubleOrNull()?.let { it != 0.0 } ?: false
        }
    }
}

/** A hashed card value holds an unpaired surrogate. The server refuses such a payment card when it is made (approval_sign.UnhashableCard). */
class UnhashableCard(key: String) : IllegalArgumentException("unpaired surrogate in $key")

/** What the Allow of a payment came to on this phone. */
sealed interface ApprovalSignOutcome {
    /** [sig] is null when this phone cannot sign (the server then decides, as before) */
    data class Ready(val sig: String?, val sigV: Int = 1) : ApprovalSignOutcome
    /** The owner backed out: the card stays open, nothing is sent */
    data object Cancelled : ApprovalSignOutcome
    /** The card stays open and [error] says why */
    data class Failed(val error: ChatError) : ApprovalSignOutcome
}

/** The owner's check and the signature of an Allow of a payment (suspends until the check is answered). */
suspend fun signPaymentAllow(signer: ApprovalSigner, approvalId: String, issuedAt: Long, sigV: Int = 1, cardHash: String = ""): ApprovalSignOutcome {
    if (!signer.available) return ApprovalSignOutcome.Ready(null)
    // the card offers v2 but its hash could not be made: refused and told, nothing is signed or sent (never a v1 downgrade)
    if (sigV == ApprovalSignRules.SIG_V2 && cardHash.isEmpty()) return ApprovalSignOutcome.Failed(ChatError.Localized(Res.string.approval_sign_failed))
    val v2 = sigV == ApprovalSignRules.SIG_V2 && cardHash.isNotEmpty()   // the card offers v2 and its hash was made from the raw card
    val title = loadString(Res.string.approval_sign_title)
    val subtitle = loadString(Res.string.approval_sign_subtitle)
    val done = suspendCancellableCoroutine<ApprovalSigned> { k ->
        val message = if (v2) ApprovalSignRules.messageV2(approvalId, true, issuedAt, cardHash) else ApprovalSignRules.message(approvalId, true, issuedAt)
        signer.sign(message, title, subtitle) { k.resume(it) }
    }
    return when (done) {
        is ApprovalSigned.Ok -> ApprovalSignOutcome.Ready(done.sig, if (v2) ApprovalSignRules.SIG_V2 else 1)
        ApprovalSigned.Cancelled -> ApprovalSignOutcome.Cancelled
        ApprovalSigned.NoLock -> ApprovalSignOutcome.Failed(ChatError.Localized(Res.string.keyguard_no_lock))
        ApprovalSigned.KeyLost -> ApprovalSignOutcome.Failed(ChatError.Localized(Res.string.approval_sign_key_lost))
        is ApprovalSigned.Failed -> ApprovalSignOutcome.Failed(ChatError.Localized(Res.string.approval_sign_failed))
    }
}

/** What a refused payment Allow (403 signature_required / bad_signature) says. */
object ApprovalSignErrors {
    fun isSignature(e: ApiError): Boolean = e.code == ApprovalSignRules.SIGNATURE_REQUIRED || e.code == ApprovalSignRules.BAD_SIGNATURE

    /** Desktop (no key) gets the fixed "approve on the phone" line; a phone shows the server's own message. */
    fun error(e: ApiError, signerAvailable: Boolean): ChatError {
        if (e.code == ApprovalSignRules.SIGNATURE_REQUIRED && !signerAvailable) return ChatError.Localized(Res.string.approval_pay_on_phone)
        val serverMessage = (e.detailJson?.get("message") as? JsonPrimitive)?.takeIf { it.isString }?.content
        return serverMessage?.takeIf { it.isNotBlank() }?.let { ChatError.Message(it) } ?: ChatError.Localized(Res.string.approval_sign_failed)
    }
}

/** What registering this phone's approval key with one server came to. */
enum class ApprovalKeyState {
    /** Not tried yet, or only passing failures so far (no network, a server error): nothing is said */
    UNKNOWN,
    REGISTERED,
    /** 404: a server that does not know approval keys takes payment approvals without a signature: nothing is said (owner, 2026-11-29) */
    SERVER_TOO_OLD,
    /** 403 signature_required / bad_signature: the server keeps another key for this phone (its keystore was wiped): remove and pair again */
    PAIR_AGAIN,
    /** The server refused the key some other way (not a P-256 key, the master token): payments may not be approvable from this phone */
    REFUSED,
}

/** Registers this phone's approval key with the server once per key (POST /api/devices/approval-key) and keeps what came of it. */
object ApprovalKeyRegistrar {
    private val _states = MutableStateFlow<Map<String, ApprovalKeyState>>(emptyMap())
    val states: StateFlow<Map<String, ApprovalKeyState>> = _states

    /** The same normalisation as the signer's "registered" key */
    fun serverKey(baseUrl: String): String = baseUrl.trimEnd('/').lowercase()

    fun stateFor(baseUrl: String?): ApprovalKeyState = baseUrl?.let { states.value[serverKey(it)] } ?: ApprovalKeyState.UNKNOWN

    /**
     * The state a failed registration means; null = no change (a passing failure, or one another screen handles). The server answers 200 to
     * the key it already holds (no signature needed), so a 403 signature_required / bad_signature always means ANOTHER key: pair again.
     */
    internal fun classify(e: ApiError): ApprovalKeyState? = when {
        e.isTransient || e.isUnauthorized || e.isAppTooOld -> null
        e.status == 404 -> ApprovalKeyState.SERVER_TOO_OLD
        e.status == 403 && (e.code == ApprovalSignRules.SIGNATURE_REQUIRED || e.code == ApprovalSignRules.BAD_SIGNATURE) -> ApprovalKeyState.PAIR_AGAIN
        else -> ApprovalKeyState.REFUSED
    }

    private fun set(baseUrl: String, state: ApprovalKeyState) = _states.update { it + (serverKey(baseUrl) to state) }

    /** What was said about this server is dropped (signed out, paired again, the key made again). */
    fun forget(baseUrl: String) = _states.update { it - serverKey(baseUrl) }

    private val one = Mutex()   // one registration at a time: two starts at once would race into a false 403

    suspend fun refresh(signer: ApprovalSigner, api: KeloApi) {
        if (!signer.available) return
        one.withLock {
            val pub = signer.publicKey() ?: return
            if (signer.registered(api.baseUrl, pub)) { set(api.baseUrl, ApprovalKeyState.REGISTERED); return }
            try {
                api.post<JsonElement>("/api/devices/approval-key", buildJsonObject {
                    put("alg", APPROVAL_ALG)
                    put("public_key", pub)
                })
                signer.markRegistered(api.baseUrl, pub)
                set(api.baseUrl, ApprovalKeyState.REGISTERED)
            } catch (e: CancellationException) {
                throw e
            } catch (e: ApiError) {
                classify(e)?.let { set(api.baseUrl, it) }   // 404 an older server; 403 another key (wiped keystore): pair again
            }
        }
    }
}

/** The one line a failed registration is told in (Devices, an open payment card); null = nothing to say. */
object ApprovalKeyNotice {
    fun line(state: ApprovalKeyState): StringResource? = when (state) {
        ApprovalKeyState.PAIR_AGAIN -> Res.string.approval_key_pair_again
        ApprovalKeyState.REFUSED -> Res.string.approval_key_not_registered
        else -> null
    }
}
