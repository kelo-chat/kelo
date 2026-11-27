package chat.kelo.desktop

import androidx.compose.ui.test.junit4.ComposeContentTestRule
import androidx.compose.ui.test.junit4.createComposeRule
import org.junit.rules.TestRule
import org.junit.rules.Timeout
import org.junit.runner.Description
import org.junit.runners.model.Statement
import java.util.concurrent.TimeUnit

/**
 * The time one desktop UI test may take. A test that is still running then fails with JUnit's "test timed out after ..." and the
 * stack of the stuck thread (where it waits), and the run goes on with the next test, instead of the whole test task hanging until
 * its own 40-minute limit (build.gradle.kts) cuts it with no name and no stack. The value is not a new one: it is XCTest's default
 * per-test time allowance (`executionTimeAllowance`, 600 s), the same 10 minutes as release-images.yml's short job. The longest
 * desktop UI test measured on the build Mac is ScreenSweepTest: 470.5 s (english) and 468.3 s (korean) in the full desktop run on
 * 2026-11-27 (456.6 s and 453.1 s in an earlier run that day), about three quarters of this limit. Raise the number only with a measured reason, not to make a slow test pass.
 */
const val UI_TEST_TIMEOUT_MINUTES = 10L

/** The per-test limit as a JUnit rule, for a test class that draws with `runDesktopComposeUiTest` (no compose rule). */
fun uiTestTimeout(): TestRule = Timeout.builder().withTimeout(UI_TEST_TIMEOUT_MINUTES, TimeUnit.MINUTES).withLookingForStuckThread(true).build()

/**
 * `createComposeRule()` inside the per-test limit. The limit wraps the compose rule from outside, so the window, the test and the
 * clean-up all run on the one thread JUnit's timeout starts (a separate timeout rule could end up inside the compose rule and run the
 * test on another thread than the window was made on).
 */
fun timedComposeRule(): ComposeContentTestRule = TimedComposeRule(createComposeRule())

private class TimedComposeRule(private val inner: ComposeContentTestRule) : ComposeContentTestRule by inner {
    override fun apply(base: Statement, description: Description): Statement =
        uiTestTimeout().apply(inner.apply(base, description), description)
}
