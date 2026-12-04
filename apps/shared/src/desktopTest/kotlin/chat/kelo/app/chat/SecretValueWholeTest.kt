package chat.kelo.app.chat

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.ExperimentalTestApi
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.performTextReplacement
import androidx.compose.ui.test.runComposeUiTest
import chat.kelo.app.ui.theme.KeloTheme
import kotlin.test.Test
import kotlin.test.assertEquals

/**
 * A secret the owner pastes is kept whole: a service-account key is longer than 4096 characters, and a cut value is a broken
 * credential. The field a secret is typed into holds the whole text.
 */
@OptIn(ExperimentalTestApi::class)
class SecretValueWholeTest {
    @Test fun aLongSecretValueIsKeptWhole() = runComposeUiTest {
        val long = "{\"type\":\"service_account\",\"private_key\":\"" + "k".repeat(5_000) + "\"}"
        var sent by mutableStateOf("")   // what the field hands to its owner (the sheet keeps it in memory)
        setContent {
            KeloTheme {
                var value by remember { mutableStateOf("") }
                var shown by remember { mutableStateOf(false) }
                SecretValueField(value, { value = it; sent = it }, shown, onShown = { shown = it })
            }
        }
        onNode(hasSetTextAction()).performTextReplacement(long)
        waitForIdle()
        assertEquals(long.length, sent.length)
        assertEquals(long, sent)
    }
}
