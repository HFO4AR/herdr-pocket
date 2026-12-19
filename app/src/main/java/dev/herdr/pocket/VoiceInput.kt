package dev.herdr.pocket

import android.Manifest
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import org.json.JSONObject
import java.util.Locale

/**
 * Pure helpers for speech recognition text assembly, audio-level normalization, and user-facing
 * error messages. Kept Android-framework-light so JVM unit tests can cover them directly.
 */
object VoiceLogic {
    // Standard SpeechRecognizer error constants (mirrored here so JVM unit tests do not depend on stubs).
    const val ERR_NETWORK_TIMEOUT = 1
    const val ERR_NETWORK = 2
    const val ERR_AUDIO = 3
    const val ERR_SERVER = 4
    const val ERR_CLIENT = 5
    const val ERR_SPEECH_TIMEOUT = 6
    const val ERR_NO_MATCH = 7
    const val ERR_RECOGNIZER_BUSY = 8
    const val ERR_INSUFFICIENT_PERMISSIONS = 9
    const val ERR_TOO_MANY_REQUESTS = 10
    const val ERR_SERVER_DISCONNECTED = 11
    const val ERR_LANGUAGE_NOT_SUPPORTED = 12
    const val ERR_LANGUAGE_UNAVAILABLE = 13

    /** Combines stable and unstable partial transcripts without duplicating an already-present tail. */
    fun combinePartial(stable: String?, unstable: String?): String {
        val rawA = stable.orEmpty()
        val rawB = unstable.orEmpty()
        val a = rawA.trim()
        val b = rawB.trim()
        if (b.isEmpty()) return a
        if (a.isEmpty()) return b
        if (a.endsWith(b)) return a
        val hadSpace = rawA.last().isWhitespace() || rawB.first().isWhitespace()
        val needSpace = hadSpace || (a.last().isAsciiWord() && b.first().isAsciiWord())
        return if (needSpace) "$a $b" else "$a$b"
    }

    /** Picks the first non-blank recognition hypothesis, falling back to the last partial text. */
    fun pickFinalText(results: List<String>?, fallbackPartial: String?): String {
        val best = results?.firstOrNull { it.isNotBlank() }?.trim().orEmpty()
        if (best.isNotEmpty()) return best
        return fallbackPartial.orEmpty().trim()
    }

    /** Maps Android's rmsdB (~ -2..10 dB) into a 0..100 integer for the recording waveform. */
    fun normalizeRms(rmsdB: Float): Int {
        if (!rmsdB.isFinite()) return 0
        val norm = ((rmsdB + 2f) / 12f * 100f).toInt()
        return norm.coerceIn(0, 100)
    }

    /** Maps SpeechRecognizer error codes to a stable short code and a plain Chinese explanation. */
    fun errorInfo(error: Int): Pair<String, String> = when (error) {
        ERR_NO_MATCH, ERR_SPEECH_TIMEOUT -> "no_speech" to "没听清，按住再说一遍"
        ERR_AUDIO -> "audio" to "麦克风录音失败"
        ERR_INSUFFICIENT_PERMISSIONS -> "permission" to "没有麦克风权限，请在系统设置里允许 Herdr Pocket 使用麦克风"
        ERR_NETWORK, ERR_NETWORK_TIMEOUT -> "network" to "系统语音识别需要联网，或在系统设置里下载离线语音包"
        ERR_RECOGNIZER_BUSY -> "busy" to "系统语音识别正忙，稍后再试"
        ERR_SERVER, ERR_SERVER_DISCONNECTED -> "server" to "系统语音服务暂时不可用"
        ERR_LANGUAGE_NOT_SUPPORTED, ERR_LANGUAGE_UNAVAILABLE -> "language" to "系统不支持当前语言的语音识别"
        ERR_TOO_MANY_REQUESTS -> "rate_limit" to "语音识别请求太频繁，稍后再试"
        ERR_CLIENT -> "client" to "语音识别未能启动，请重试"
        else -> "failed" to "语音识别失败"
    }

    private fun Char.isAsciiWord(): Boolean = (this in 'a'..'z') || (this in 'A'..'Z') || (this in '0'..'9')
}

/**
 * Native speech-to-text controller for Herdr Pocket (Main thread only).
 *
 * Uses Android's built-in [SpeechRecognizer] for hold-to-speak live partial transcription, with
 * automatic fallback to [RecognizerIntent.ACTION_RECOGNIZE_SPEECH] when no bound recognition
 * service is available (or fails to bind before becoming ready). No third-party SDKs, no network
 * calls of our own, and no audio files are persisted.
 */
class VoiceInput(
    private val activity: Activity,
    private val requestAudioCode: Int,
    private val dialogCode: Int,
    private val emit: (JSONObject) -> Unit
) {
    private val main = Handler(Looper.getMainLooper())
    private var recognizer: SpeechRecognizer? = null
    private var activeId: String? = null
    private var dialogId: String? = null
    private var pendingPermissionId: String? = null
    private var activeLang: String = ""
    private var lastPartial: String = ""
    private var readySeen = false
    private var stopping = false
    private var lastRmsAt = 0L
    private var stopTimeout: Runnable? = null

    /**
     * Starts a voice input session. Must be called on the main thread.
     * Returns `{mode: "inline" | "dialog" | "permission", id}`.
     */
    fun start(id: String, language: String = ""): JSONObject {
        val lang = language.trim().take(32)
        // Prefer inline SpeechRecognizer (real-time partial results while holding the button).
        if (hasInlineRecognizer(activity)) {
            if (activity.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                cancelAll()
                pendingPermissionId = id
                activity.requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), requestAudioCode)
                return JSONObject().put("mode", "permission").put("id", id)
            }
            cancelAll()
            val sr = createRecognizer(activity)
            if (sr != null) {
                activeId = id
                activeLang = lang
                lastPartial = ""
                readySeen = false
                stopping = false
                lastRmsAt = 0L
                recognizer = sr
                sr.setRecognitionListener(listenerFor(id))
                try {
                    sr.startListening(buildIntent(activity, lang))
                    return JSONObject().put("mode", "inline").put("id", id)
                } catch (_: Exception) {
                    cleanupInline()
                    // Fall through to dialog fallback if available.
                }
            }
        }
        // Fallback: system speech recognition dialog (no RECORD_AUDIO needed by our app).
        if (launchDialog(id, lang)) {
            return JSONObject().put("mode", "dialog").put("id", id)
        }
        throw Friendly("voice_unavailable", "手机上没有可用的系统语音识别服务，可在系统设置里启用或使用输入法自带语音")
    }

    /** User released the mic button: ask SpeechRecognizer to finalize and deliver results. */
    fun stop(id: String) {
        if (activeId != id) return
        val sr = recognizer ?: return
        if (stopping) return
        stopping = true
        try { sr.stopListening() } catch (_: Exception) { }
        scheduleStopTimeout(id)
    }

    /** User slid up to cancel, left the chat, or app paused: discard any active session silently. */
    fun cancel(id: String = "") {
        if (id.isNotEmpty() && activeId != id && dialogId != id) return
        cancelAll()
    }

    fun cancelAll() {
        val sr = recognizer
        activeId = null
        dialogId = null
        lastPartial = ""
        readySeen = false
        stopping = false
        clearTimeout()
        recognizer = null
        if (sr != null) {
            try { sr.cancel() } catch (_: Exception) { }
            try { sr.destroy() } catch (_: Exception) { }
        }
    }

    fun onPermissionResult(grantResults: IntArray) {
        val id = pendingPermissionId ?: return
        pendingPermissionId = null
        val granted = grantResults.firstOrNull() == PackageManager.PERMISSION_GRANTED
        if (granted) {
            emit(event(id, "permission_granted"))
        } else {
            val permanent = !activity.shouldShowRequestPermissionRationale(Manifest.permission.RECORD_AUDIO)
            emit(event(id, "permission_denied").put("permanent", permanent))
        }
    }

    fun onDialogResult(resultCode: Int, data: Intent?) {
        val id = dialogId ?: return
        dialogId = null
        if (resultCode != Activity.RESULT_OK) {
            emit(event(id, "cancelled"))
            return
        }
        val text = VoiceLogic.pickFinalText(data?.getStringArrayListExtra(RecognizerIntent.EXTRA_RESULTS), null)
        if (text.isNotEmpty()) {
            emit(event(id, "result").put("text", text))
        } else {
            emit(event(id, "error").put("code", "no_speech").put("message", "没听清，再说一遍"))
        }
    }

    /**
     * Releases any inline microphone capture when the Activity leaves the foreground, without
     * cancelling a pending system permission dialog or [RecognizerIntent] fallback Activity.
     */
    fun onPause() {
        val id = activeId ?: return
        val sr = recognizer
        cleanupInline()
        if (sr != null) {
            try { sr.cancel() } catch (_: Exception) { }
        }
        emit(event(id, "cancelled"))
    }

    fun destroy() {
        pendingPermissionId = null
        cancelAll()
    }

    private fun listenerFor(id: String) = object : RecognitionListener {
        override fun onReadyForSpeech(params: Bundle?) {
            if (activeId != id) return
            readySeen = true
            emit(event(id, "ready"))
        }

        override fun onBeginningOfSpeech() {
            if (activeId != id) return
            emit(event(id, "speaking"))
        }

        override fun onRmsChanged(rmsdB: Float) {
            if (activeId != id || stopping) return
            val now = SystemClock.uptimeMillis()
            if (now - lastRmsAt < 75L) return
            lastRmsAt = now
            emit(event(id, "level").put("level", VoiceLogic.normalizeRms(rmsdB)))
        }

        override fun onBufferReceived(buffer: ByteArray?) {}
        override fun onEndOfSpeech() {
            if (activeId != id) return
            stopping = true
            emit(event(id, "finishing"))
            scheduleStopTimeout(id)
        }

        override fun onPartialResults(partialResults: Bundle?) {
            if (activeId != id) return
            val stable = partialResults?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)?.firstOrNull()
            val unstable = partialResults?.getStringArrayList("android.speech.extra.UNSTABLE_TEXT")?.firstOrNull()
            val text = VoiceLogic.combinePartial(stable, unstable)
            if (text.isNotEmpty()) {
                lastPartial = text
                emit(event(id, "partial").put("text", text))
            }
        }

        override fun onResults(results: Bundle?) {
            if (activeId != id) return
            val text = VoiceLogic.pickFinalText(
                results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION),
                lastPartial
            )
            cleanupInline()
            if (text.isNotEmpty()) {
                emit(event(id, "result").put("text", text))
            } else {
                emit(event(id, "error").put("code", "no_speech").put("message", "没听清，按住再说一遍"))
            }
        }

        override fun onError(error: Int) {
            if (activeId != id) return
            val partial = lastPartial
            val wasReady = readySeen
            val lang = activeLang
            cleanupInline()
            // When released quickly after partial words arrived, some engines emit NO_MATCH / TIMEOUT.
            if ((error == VoiceLogic.ERR_NO_MATCH || error == VoiceLogic.ERR_SPEECH_TIMEOUT) && partial.isNotBlank()) {
                emit(event(id, "result").put("text", partial))
                return
            }
            // Some ROMs advertise a stub RecognitionService that immediately fails to bind before ready.
            if (!wasReady && (error == VoiceLogic.ERR_CLIENT || error == VoiceLogic.ERR_SERVER_DISCONNECTED) && launchDialog(id, lang)) {
                emit(event(id, "fallback_dialog"))
                return
            }
            val (code, message) = VoiceLogic.errorInfo(error)
            emit(event(id, "error").put("code", code).put("message", message))
        }

        override fun onEvent(eventType: Int, params: Bundle?) {}
    }

    private fun scheduleStopTimeout(id: String) {
        clearTimeout()
        val task = Runnable {
            if (activeId != id) return@Runnable
            val partial = lastPartial
            cleanupInline()
            if (partial.isNotBlank()) {
                emit(event(id, "result").put("text", partial))
            } else {
                emit(event(id, "error").put("code", "timeout").put("message", "语音识别超时，请再试一次"))
            }
        }
        stopTimeout = task
        main.postDelayed(task, 4500L)
    }

    private fun clearTimeout() {
        stopTimeout?.let { main.removeCallbacks(it) }
        stopTimeout = null
    }

    private fun cleanupInline() {
        val sr = recognizer
        activeId = null
        lastPartial = ""
        readySeen = false
        stopping = false
        clearTimeout()
        recognizer = null
        if (sr != null) {
            try { sr.destroy() } catch (_: Exception) { }
        }
    }

    private fun launchDialog(id: String, lang: String): Boolean {
        val intent = buildIntent(activity, lang).putExtra(RecognizerIntent.EXTRA_PROMPT, "请说话…")
        if (intent.resolveActivity(activity.packageManager) == null) return false
        return try {
            dialogId = id
            activity.startActivityForResult(intent, dialogCode)
            true
        } catch (_: Exception) {
            dialogId = null
            false
        }
    }

    private fun event(id: String, state: String) = JSONObject()
        .put("type", "voice")
        .put("id", id)
        .put("state", state)

    companion object {
        private fun hasInlineRecognizer(context: Context): Boolean {
            if (SpeechRecognizer.isRecognitionAvailable(context)) return true
            if (Build.VERSION.SDK_INT >= 31 && SpeechRecognizer.isOnDeviceRecognitionAvailable(context)) return true
            return false
        }

        private fun createRecognizer(context: Context): SpeechRecognizer? = try {
            when {
                SpeechRecognizer.isRecognitionAvailable(context) -> SpeechRecognizer.createSpeechRecognizer(context)
                Build.VERSION.SDK_INT >= 31 && SpeechRecognizer.isOnDeviceRecognitionAvailable(context) ->
                    SpeechRecognizer.createOnDeviceSpeechRecognizer(context)
                else -> null
            }
        } catch (_: Exception) {
            null
        }

        private fun buildIntent(context: Context, language: String): Intent {
            val lang = language.ifEmpty { Locale.getDefault().toLanguageTag() }
            return Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
                putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
                putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true)
                putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1)
                putExtra(RecognizerIntent.EXTRA_CALLING_PACKAGE, context.packageName)
                putExtra(RecognizerIntent.EXTRA_LANGUAGE, lang)
                putExtra(RecognizerIntent.EXTRA_LANGUAGE_PREFERENCE, lang)
                putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_COMPLETE_SILENCE_LENGTH_MILLIS, 4000L)
                putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_POSSIBLY_COMPLETE_SILENCE_LENGTH_MILLIS, 3000L)
            }
        }
    }
}
