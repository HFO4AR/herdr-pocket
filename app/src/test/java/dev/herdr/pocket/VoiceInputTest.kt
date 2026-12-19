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
}
