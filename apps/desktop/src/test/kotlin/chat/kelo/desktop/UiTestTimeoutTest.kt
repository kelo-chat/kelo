package chat.kelo.desktop

import org.junit.Assert.assertEquals
import org.junit.Test
import java.io.File

/** Every desktop UI test runs inside the per-test limit (UiTestTimeout.kt), so a test that hangs fails with its name and stack. */
class UiTestTimeoutTest {
    @Test fun everyUiTestHasTheLimit() {
        val draws = Regex("""\bcreateComposeRule\(|\brunDesktopComposeUiTest\(|\brunComposeUiTest\(""")
        val limited = Regex("""\btimedComposeRule\(\)|\buiTestTimeout\(\)""")
        val missing = File("src/test/kotlin").walkTopDown()
            .filter { it.isFile && it.extension == "kt" && it.name != "UiTestTimeout.kt" && it.name != "UiTestTimeoutTest.kt" }
            .filter { f -> f.readText().let { draws.containsMatchIn(it) && !limited.containsMatchIn(it) } }
            .map { it.name }.sorted().toList()
        assertEquals("UI tests without the per-test limit (use timedComposeRule() or @get:Rule val timeout = uiTestTimeout())", emptyList<String>(), missing)
    }

    @Test fun composeRulesAreMadeOnlyInsideTheLimit() {
        val bare = File("src/test/kotlin").walkTopDown()
            .filter { it.isFile && it.extension == "kt" && it.name != "UiTestTimeout.kt" && it.name != "UiTestTimeoutTest.kt" }
            .filter { Regex("""\bcreateComposeRule\(""").containsMatchIn(it.readText()) }
            .map { it.name }.sorted().toList()
        assertEquals("createComposeRule() outside timedComposeRule()", emptyList<String>(), bare)
    }
}
