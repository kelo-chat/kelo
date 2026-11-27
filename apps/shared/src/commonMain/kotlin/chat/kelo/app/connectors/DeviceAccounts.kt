package chat.kelo.app.connectors

/** What a code-connected service's panel shows (the same steps as iOS `DevicePanelStep`). */
enum class DeviceStep { CONNECTED, WAITING, WEB_SIGN_IN, REGISTER, START_CODE }

/** A line after a sign-in ended connected on a service with several accounts. [address]: the account signed in with. */
sealed interface FlowNote {
    /** Signing one account in again was done with another account: that one was added as a new account. */
    data class OtherAccount(val address: String) : FlowNote

    /** "Add another account" was done with an account that is already connected: only its sign-in was renewed. */
    data class Renewed(val address: String) : FlowNote
}

/**
 * Several accounts of one code-connected service (Microsoft; server microsoft_accounts.py), apart from the UI. The iPhone app follows
 * the same rules (KeloCore DeviceAccountRules.swift). A server from before several accounts sends no `multi` / `accounts`: every rule
 * then gives today's one-account panel.
 */
object DeviceAccountRules {
    /** The accounts to list: only for a service with several, entries without an item left out. */
    fun accounts(p: OAuthProvider): List<OAuthAccount> = if (p.multi) p.accounts.filter { it.item.isNotBlank() } else emptyList()

    /** The panel lists accounts (one block each) instead of the one-account "connected" block. */
    fun listMode(p: OAuthProvider): Boolean = p.connected && accounts(p).isNotEmpty()

    /**
     * Which step shows. [adding]: "add another account" was chosen (or the chat card asked for it); it only counts for a service with
     * several accounts. Without it the steps are exactly the one-account panel's.
     */
    fun step(p: OAuthProvider, flow: OAuthFlow?, byCode: Boolean, editingClientId: Boolean, adding: Boolean): DeviceStep {
        val add = adding && p.multi
        return when {
            p.connected && (flow?.status == "connected" || (flow == null && !add)) -> DeviceStep.CONNECTED
            flow?.pending == true -> DeviceStep.WAITING
            p.web && !byCode -> DeviceStep.WEB_SIGN_IN
            !p.hasClientId || editingClientId -> DeviceStep.REGISTER
            else -> DeviceStep.START_CODE
        }
    }

    /** "Cancel" back to the account list from the code form: a service with several accounts that has one connected. */
    fun canGoBack(p: OAuthProvider, step: DeviceStep): Boolean =
        p.multi && p.connected && step != DeviceStep.CONNECTED && step != DeviceStep.WAITING

    /** The chat card's "Notify agent": when the card was asked to add another account, only once its own sign-in added one
     *  ([signedIn]: this card's own sign-in added an account, kept with the chat item). */
    fun notify(addAccount: Boolean, signedIn: Boolean): Boolean = !addAccount || signedIn

    /** This attempt added an account (a NEW one: a sign-in that only renewed a connected account is not it). */
    fun addedAccount(flow: OAuthFlow?): Boolean = flow != null && flow.status == "connected" && flow.added

    /** A panel opened by a card asked to add an account starts on the add form only until that card's sign-in added one. */
    fun startsAdding(addAccount: Boolean, signedIn: Boolean): Boolean = addAccount && !signedIn

    /** The line after a sign-in ([wanted]: the account it signed in again, "" when adding); null when there is nothing to say. */
    fun flowNote(flow: OAuthFlow?, wanted: String): FlowNote? {
        if (flow == null || flow.status != "connected" || flow.item.isEmpty()) return null   // an older server says nothing about it
        return when {
            flow.otherAccount -> FlowNote.OtherAccount(flow.account)
            wanted.isEmpty() && !flow.added -> FlowNote.Renewed(flow.account)
            else -> null
        }
    }

    /** An account's title: its address; the service's name when the server knows none (never the vault item). */
    fun title(a: OAuthAccount, service: String): String = a.address.ifBlank { service }

    /** The permission an account was given, in the server's words; null when not known. */
    fun scopeLabel(p: OAuthProvider, a: OAuthAccount): String? =
        p.scopes.firstOrNull { it.id == a.grantedScope }?.label?.takeIf { it.isNotBlank() }

    /** The detail page's own "Disconnect" under a broken connection. Never for a service whose panel lists several accounts (each account
     *  there has its own disconnect naming its address); for a device connector ([connect] "device") only once its provider ([device],
     *  the one with id [via]) is read. Every other connector keeps it. */
    fun headerDisconnect(connect: String?, via: String, device: OAuthProvider?): Boolean =
        connect != "device" || (device != null && device.id == via && !listMode(device))

    /** The detail page's one "Permissions" fact: none for a service with several accounts (each account's block says its own). */
    fun detailScope(p: OAuthProvider?): OAuthScope? = if (p?.multi == true) null else ConnectorRules.grantedScope(p)
}
