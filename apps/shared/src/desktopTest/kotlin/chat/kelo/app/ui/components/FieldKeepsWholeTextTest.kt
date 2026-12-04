package chat.kelo.app.ui.components

import androidx.compose.material3.MaterialTheme
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.test.ExperimentalTestApi
import androidx.compose.ui.test.performTextReplacement
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.runComposeUiTest
import androidx.compose.ui.platform.testTag
import kotlin.test.Test
import kotlin.test.assertEquals

/** What the owner types or pastes is never cut by a field: the text the field reports is the text in the box. */
@OptIn(ExperimentalTestApi::class)
class FieldKeepsWholeTextTest {
    @Test fun aLongPasteInAFieldWithoutACountIsKeptWhole() = runComposeUiTest {
        val pasted = "가나다 ".repeat(400)               // 1,600 characters
        var seen by mutableStateOf("")
        setContent {
            MaterialTheme {
                KeloTextField(seen, { seen = it }, "hint", singleLine = false, modifier = Modifier.testTag("field"))
            }
        }
        onNodeWithTag("field").performTextReplacement(pasted)
        waitForIdle()
        assertEquals(pasted, seen)
    }
}
