package dev.herdr.pocket

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class VoiceInputTest {
    @Test
    fun combinePartialJoinsChineseAndEnglishCleanly() {
        assertEquals("帮我看一下报错", VoiceLogic.combinePartial("帮我看一下", "报错"))
        assertEquals("fix login bug", VoiceLogic.combinePartial("fix login", "bug"))
        assertEquals("帮我看一下 bug", VoiceLogic.combinePartial("帮我看一下 ", "bug"))
        assertEquals("已经有了", VoiceLogic.combinePartial("已经有了", "有了"))
        assertEquals("只有前半句", VoiceLogic.combinePartial("只有前半句", "   "))
        assertEquals("只有后半句", VoiceLogic.combinePartial("", "只有后半句"))
        assertEquals("", VoiceLogic.combinePartial(null, null))
    }

    @Test
    fun pickFinalTextPrefersResultsAndFallsBackToPartial() {
        assertEquals("最终结果", VoiceLogic.pickFinalText(listOf("", "  ", "最终结果", "备选"), "临时文本"))
        assertEquals("临时文本", VoiceLogic.pickFinalText(emptyList(), " 临时文本 "))
        assertEquals("临时文本", VoiceLogic.pickFinalText(null, "临时文本"))
        assertEquals("", VoiceLogic.pickFinalText(listOf("   "), "   "))
    }

    @Test
    fun normalizeRmsClampsAndHandlesNonFinite() {
        assertEquals(0, VoiceLogic.normalizeRms(-5f))
        assertEquals(0, VoiceLogic.normalizeRms(-2f))
        assertEquals(50, VoiceLogic.normalizeRms(4f))
        assertEquals(100, VoiceLogic.normalizeRms(10f))
        assertEquals(100, VoiceLogic.normalizeRms(24f))
        assertEquals(0, VoiceLogic.normalizeRms(Float.NaN))
        assertEquals(0, VoiceLogic.normalizeRms(Float.POSITIVE_INFINITY))
    }

    @Test
    fun errorInfoMapsKnownCodesToFriendlyChinese() {
        val (noSpeechCode, noSpeechMsg) = VoiceLogic.errorInfo(VoiceLogic.ERR_NO_MATCH)
        assertEquals("no_speech", noSpeechCode)
        assertTrue(noSpeechMsg.contains("没听清"))

        val (permCode, permMsg) = VoiceLogic.errorInfo(VoiceLogic.ERR_INSUFFICIENT_PERMISSIONS)
        assertEquals("permission", permCode)
        assertTrue(permMsg.contains("麦克风权限"))

        val (netCode, netMsg) = VoiceLogic.errorInfo(VoiceLogic.ERR_NETWORK)
        assertEquals("network", netCode)
        assertTrue(netMsg.contains("离线语音包"))

        val (unknownCode, _) = VoiceLogic.errorInfo(999)
        assertEquals("failed", unknownCode)
    }

    @Test
    fun languageTagsAreTheOnesEnginesKnow() {
        assertEquals("zh-CN", VoiceLogic.languageTag("zh-Hans-CN"))
        assertEquals("zh-CN", VoiceLogic.languageTag("zh_CN"))
        assertEquals("zh-CN", VoiceLogic.languageTag("zh"))
        assertEquals("zh-TW", VoiceLogic.languageTag("zh-Hant"))
        assertEquals("zh-HK", VoiceLogic.languageTag("zh-Hant-HK"))
        assertEquals("en-US", VoiceLogic.languageTag("en-US-u-mu-celsius"))
        assertEquals("fr", VoiceLogic.languageTag("fr"))
        assertEquals("", VoiceLogic.languageTag(""))
        assertEquals("", VoiceLogic.languageTag("; rm -rf"))
    }

    @Test
    fun everyInstalledEngineGetsItsTurnInOrder() {
        val installed = listOf("google/a", "vendor/b", "ime/c")
        assertEquals(listOf("vendor/b", "google/a", "ime/c"), VoiceLogic.engineOrder(installed, "vendor/b", null, emptySet()))
        assertEquals(listOf("ime/c", "vendor/b", "google/a"), VoiceLogic.engineOrder(installed, "vendor/b", "ime/c", emptySet()))
        assertEquals(listOf("google/a", "ime/c"), VoiceLogic.engineOrder(installed, "vendor/b", null, setOf("vendor/b")))
        // The system setting often names an engine that is gone; a remembered one may be uninstalled.
        assertEquals(installed, VoiceLogic.engineOrder(installed, "gone/x", "gone/y", emptySet()))
        assertEquals(emptyList<String>(), VoiceLogic.engineOrder(emptyList(), "gone/x", null, emptySet()))
    }

    @Test
    fun onlyEngineFaultsMoveOnToTheNextEngine() {
        for (e in listOf(VoiceLogic.ERR_INSUFFICIENT_PERMISSIONS, VoiceLogic.ERR_NETWORK, VoiceLogic.ERR_CLIENT, VoiceLogic.ERR_SERVER,
            VoiceLogic.ERR_LANGUAGE_NOT_SUPPORTED, VoiceLogic.NO_ANSWER, 999)) assertTrue("$e", VoiceLogic.engineFailed(e))
        for (e in listOf(VoiceLogic.ERR_NO_MATCH, VoiceLogic.ERR_SPEECH_TIMEOUT, VoiceLogic.ERR_TOO_MANY_REQUESTS)) assertTrue("$e", !VoiceLogic.engineFailed(e))
        assertTrue(VoiceLogic.engineReason(VoiceLogic.ERR_INSUFFICIENT_PERMISSIONS).contains("它自己"))
    }
}
