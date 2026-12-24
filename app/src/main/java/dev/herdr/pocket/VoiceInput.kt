package dev.herdr.pocket

import android.Manifest
import android.app.Activity
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.Settings
import android.speech.RecognitionListener
import android.speech.RecognitionService
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import org.json.JSONArray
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

    /**
     * The language as recognition engines name it. Phones set to Chinese report `zh-Hans-CN`; many engines
     * only know `zh-CN` and answer "language not supported" (or nothing) to the script form.
     */
    fun languageTag(tag: String): String {
        val parts = tag.trim().replace('_', '-').split('-').filter { it.isNotEmpty() }
        val language = parts.firstOrNull()?.lowercase(Locale.ROOT).orEmpty()
        if (!Regex("[a-z]{2,3}").matches(language)) return ""
        val script = parts.drop(1).firstOrNull { it.length == 4 && it.all { c -> c.isLetter() } }?.lowercase(Locale.ROOT)
        val region = parts.drop(1).firstOrNull { Regex("[A-Za-z]{2}|[0-9]{3}").matches(it) }?.uppercase(Locale.ROOT)
            ?: if (language != "zh") null else if (script == "hant") "TW" else "CN"
        return if (region == null) language else "$language-$region"
    }

    /**
     * The engine itself does not work here, whatever is said: another one may. Not hearing words, or being
     * asked too often, says nothing about the engine. The app holds the microphone permission by the time
     * it listens, so "insufficient permissions" is the engine's own missing permission.
     */
    fun engineFailed(error: Int): Boolean = error !in setOf(ERR_NO_MATCH, ERR_SPEECH_TIMEOUT, ERR_TOO_MANY_REQUESTS)

    /** Which engines to try, in order: the one that worked last, the system's choice, then the others; [failed] ones are left out. */
    fun engineOrder(installed: List<String>, systemChoice: String?, worked: String?, failed: Set<String>): List<String> =
        (listOfNotNull(worked, systemChoice).filter { it in installed } + installed).distinct().filter { it !in failed }

    /** Why an engine was given up, for the list the person sees. */
    fun engineReason(error: Int): String = when (error) {
        ERR_INSUFFICIENT_PERMISSIONS -> "它自己没有麦克风权限"
        ERR_NETWORK, ERR_NETWORK_TIMEOUT -> "连不上它的服务器"
        ERR_LANGUAGE_NOT_SUPPORTED, ERR_LANGUAGE_UNAVAILABLE -> "不支持当前语言"
        ERR_AUDIO -> "录不了音"
        ERR_RECOGNIZER_BUSY -> "正忙"
        NO_ANSWER -> "没有反应"
        else -> "启动失败（错误 $error）"
    }
    /** Our own code next to Android's: the engine never called back. */
    const val NO_ANSWER = -1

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
 * Uses the phone's own recognition services ([SpeechRecognizer]) for hold-to-speak live transcription.
 * The system's choice is often not usable: phones sold in China may point at Google's engine, which cannot
 * reach its server, or at a vendor engine (Xiaomi's among them) that was never given the microphone, or
 * that binds and then never answers. So every installed engine gets its turn: one that fails before it
 * listens is replaced while the button is still held; one that fails later is skipped on the next press;
 * the one that worked is remembered. After the engines comes the system's speech dialog
 * ([RecognizerIntent.ACTION_RECOGNIZE_SPEECH]), and then an explanation of what was tried.
 * No third-party SDKs, no network calls of our own, and no audio files are persisted.
 */
class VoiceInput(
    private val activity: Activity,
    private val requestAudioCode: Int,
    private val dialogCode: Int,
    private val prefs: SharedPreferences,
    private val emit: (JSONObject) -> Unit
) {
    /** [component] null = Android's on-device recognizer (Android 12+). */
    private class Engine(val key: String, val component: ComponentName?, val label: String)
    private class Failure(val engine: Engine, val error: Int)

    private val main = Handler(Looper.getMainLooper())
    private var recognizer: SpeechRecognizer? = null
    private var activeId: String? = null
    private var dialogId: String? = null
    private var dialogAt = 0L
    private var pendingPermissionId: String? = null
    private var activeLang: String = ""
    private var lastPartial: String = ""
    private var readySeen = false
    private var stopping = false
    private var lastRmsAt = 0L
    private var timeout: Runnable? = null
    // The engine in use, those still to try in this session, and what went wrong with the others.
    private var engine: Engine? = null
    private var plan = ArrayDeque<Engine>()
    private val failures = ArrayList<Failure>()
    // Callbacks of a recognizer that was replaced are ignored: each one has its own turn number.
    private var turn = 0
    // Not tried again in this run while another engine is left.
    private val broken = HashSet<String>()
    private var lastError = ""

    /**
     * Starts a voice input session. Must be called on the main thread.
     * Returns `{mode: "inline" | "dialog" | "permission", id}`.
     */
    fun start(id: String, language: String = ""): JSONObject {
        val lang = VoiceLogic.languageTag(language.take(32).ifBlank { Locale.getDefault().toLanguageTag() })
        val engines = engines()
        cancelAll()
        // Prefer an inline recognizer (real-time partial results while holding the button).
        if (engines.isNotEmpty()) {
            if (activity.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                pendingPermissionId = id
                activity.requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), requestAudioCode)
                return JSONObject().put("mode", "permission").put("id", id)
            }
            failures.clear()
            plan = ArrayDeque(engines)
            activeId = id; activeLang = lang
            if (listenNext(id)) return JSONObject().put("mode", "inline").put("id", id)
            cleanupInline()
        }
        // Fallback: system speech recognition dialog (no RECORD_AUDIO needed by our app).
        if (launchDialog(id, lang)) return JSONObject().put("mode", "dialog").put("id", id)
        broken.clear()
        throw Friendly("voice_unavailable", "这台手机上没有能用的系统语音识别", details())
    }

    /** Hands the microphone to the next engine that starts. False when none is left. */
    private fun listenNext(id: String): Boolean {
        while (true) {
            val next = plan.removeFirstOrNull() ?: return false
            closeRecognizer()
            val mine = ++turn
            engine = next; lastPartial = ""; readySeen = false; stopping = false; lastRmsAt = 0L
            try {
                val sr = create(next)
                recognizer = sr
                sr.setRecognitionListener(listenerFor(id, mine))
                sr.startListening(buildIntent(activity, activeLang))
                arm(START_TIMEOUT_MS) { if (current(id, mine) && !readySeen) engineFailed(id, VoiceLogic.NO_ANSWER) }
                return true
            } catch (_: Exception) { note(next, VoiceLogic.ERR_CLIENT) }
        }
    }

    private fun current(id: String, mine: Int) = activeId == id && turn == mine

    private fun note(failed: Engine, error: Int) {
        failures.add(Failure(failed, error)); broken.add(failed.key)
        lastError = failed.key.substringBefore('/') + ":" + error
        if (prefs.getString(WORKED, null) == failed.key) prefs.edit().remove(WORKED).apply()
    }

    /** The engine in use gave up. Goes on with the next one, or says what is left to do. */
    private fun engineFailed(id: String, error: Int) {
        val failed = engine ?: return
        val partial = lastPartial; val heard = readySeen; val released = stopping; val lang = activeLang
        val proven = prefs.getString(WORKED, null) == failed.key
        // An engine that has worked here before and now cannot reach its server: that is the network.
        if (proven && (error == VoiceLogic.ERR_NETWORK || error == VoiceLogic.ERR_NETWORK_TIMEOUT || error == VoiceLogic.ERR_RECOGNIZER_BUSY)) {
            cleanupInline(); lastError = failed.key.substringBefore('/') + ":" + error
            if (partial.isNotBlank()) { emit(event(id, "result").put("text", partial)); return }
            val (code, message) = VoiceLogic.errorInfo(error)
            emit(event(id, "error").put("code", code).put("message", message)); return
        }
        if ((error == VoiceLogic.ERR_LANGUAGE_NOT_SUPPORTED || error == VoiceLogic.ERR_LANGUAGE_UNAVAILABLE) && lang.isNotEmpty()) {
            // Once more without naming a language: the engine then uses its own.
            activeLang = ""; plan.addFirst(failed)
        } else note(failed, error)
        if (partial.isNotBlank()) { cleanupInline(); emit(event(id, "result").put("text", partial)); return }
        // Nothing was said into it yet and the button is still held: the next one takes over unnoticed.
        if (!heard && !released && listenNext(id)) return
        if (plan.isNotEmpty()) {
            cleanupInline()
            emit(event(id, "error").put("code", "engine_switched").put("message", "「${failed.label}」用不了，已换另一个语音引擎，按住再说一遍"))
            return
        }
        cleanupInline()
        if (launchDialog(id, lang)) { emit(event(id, "fallback_dialog")); return }
        unusable(id)
    }

    /** Nothing on this phone worked. The next press starts over: the person may have fixed something. */
    private fun unusable(id: String) {
        broken.clear()
        emit(event(id, "error").put("code", "unusable").put("message", "这台手机的系统语音识别用不了").put("info", details()))
    }

    private fun details() = JSONObject().put("tried", JSONArray().apply {
        failures.forEach { put(JSONObject().put("name", it.engine.label).put("package", it.engine.component?.packageName.orEmpty())
            .put("error", it.error).put("reason", VoiceLogic.engineReason(it.error))) }
    })

    /** For 反馈问题: which engines the phone has and the last failure. Package names and numbers only. */
    fun info(): JSONObject = JSONObject().put("engines", JSONArray(installed().map { it.packageName }.distinct()))
        .put("system", systemChoice()?.packageName.orEmpty()).put("worked", prefs.getString(WORKED, null).orEmpty().substringBefore('/'))
        .put("last", lastError)

    /** The system page of an installed engine, where its microphone permission is; only for engines found here. */
    fun engineSettings(name: String): Intent {
        require(installed().any { it.packageName == name }) { "手机上没有这个语音引擎" }
        return Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.fromParts("package", name, null))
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
        dialogId = null
        try { recognizer?.cancel() } catch (_: Exception) { }
        cleanupInline()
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
            // A dialog that closes at once was never usable; a person needs longer to dismiss it.
            if (SystemClock.elapsedRealtime() - dialogAt < DIALOG_STUB_MS) unusable(id) else emit(event(id, "cancelled"))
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
     * `interrupted`: something came up over the app while it listened, e.g. an engine's own consent page.
     */
    fun onPause() {
        val id = activeId ?: return
        try { recognizer?.cancel() } catch (_: Exception) { }
        cleanupInline()
        emit(event(id, "cancelled").put("interrupted", true))
    }

    fun destroy() {
        pendingPermissionId = null
        cancelAll()
    }

    private fun listenerFor(id: String, mine: Int) = object : RecognitionListener {
        override fun onReadyForSpeech(params: Bundle?) {
            if (!current(id, mine)) return
            alive()
            emit(event(id, "ready"))
        }

        override fun onBeginningOfSpeech() {
            if (!current(id, mine)) return
            alive()
            emit(event(id, "speaking"))
        }

        override fun onRmsChanged(rmsdB: Float) {
            if (!current(id, mine) || stopping) return
            alive()
            val now = SystemClock.uptimeMillis()
            if (now - lastRmsAt < 75L) return
            lastRmsAt = now
            emit(event(id, "level").put("level", VoiceLogic.normalizeRms(rmsdB)))
        }

        override fun onBufferReceived(buffer: ByteArray?) {}
        override fun onEndOfSpeech() {
            if (!current(id, mine)) return
            stopping = true
            emit(event(id, "finishing"))
            scheduleStopTimeout(id)
        }

        override fun onPartialResults(partialResults: Bundle?) {
            if (!current(id, mine)) return
            alive()
            val stable = partialResults?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)?.firstOrNull()
            val unstable = partialResults?.getStringArrayList("android.speech.extra.UNSTABLE_TEXT")?.firstOrNull()
            val text = VoiceLogic.combinePartial(stable, unstable)
            if (text.isNotEmpty()) {
                lastPartial = text
                emit(event(id, "partial").put("text", text))
            }
        }

        override fun onResults(results: Bundle?) {
            if (!current(id, mine)) return
            val text = VoiceLogic.pickFinalText(
                results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION),
                lastPartial
            )
            if (text.isNotEmpty()) engine?.let { if (prefs.getString(WORKED, null) != it.key) prefs.edit().putString(WORKED, it.key).apply() }
            cleanupInline()
            if (text.isNotEmpty()) {
                emit(event(id, "result").put("text", text))
            } else {
                emit(event(id, "error").put("code", "no_speech").put("message", "没听清，按住再说一遍"))
            }
        }

        override fun onError(error: Int) {
            if (!current(id, mine)) return
            if (VoiceLogic.engineFailed(error)) { engineFailed(id, error); return }
            val partial = lastPartial
            cleanupInline()
            // When released quickly after partial words arrived, some engines emit NO_MATCH / TIMEOUT.
            if (partial.isNotBlank()) {
                emit(event(id, "result").put("text", partial))
                return
            }
            val (code, message) = VoiceLogic.errorInfo(error)
            emit(event(id, "error").put("code", code).put("message", message))
        }

        override fun onEvent(eventType: Int, params: Bundle?) {}
    }

    /** The engine listens (or shows it does): the start timeout is over, a stop timeout stays. */
    private fun alive() { if (!readySeen) { readySeen = true; if (!stopping) disarm() } }

    private fun scheduleStopTimeout(id: String) = arm(STOP_TIMEOUT_MS) {
        if (activeId == id) {
            val partial = lastPartial
            // Released and not one callback so far: that engine is the problem, not the person.
            if (!readySeen) engineFailed(id, VoiceLogic.NO_ANSWER)
            else {
                cleanupInline()
                if (partial.isNotBlank()) emit(event(id, "result").put("text", partial))
                else emit(event(id, "error").put("code", "timeout").put("message", "语音识别超时，请再试一次"))
            }
        }
    }

    private fun arm(ms: Long, action: () -> Unit) {
        disarm()
        val task = Runnable { timeout = null; action() }
        timeout = task
        main.postDelayed(task, ms)
    }
    private fun disarm() {
        timeout?.let { main.removeCallbacks(it) }
        timeout = null
    }

    private fun closeRecognizer() {
        disarm()
        val sr = recognizer; recognizer = null
        try { sr?.destroy() } catch (_: Exception) { }
    }

    private fun cleanupInline() {
        activeId = null
        engine = null
        lastPartial = ""
        readySeen = false
        stopping = false
        closeRecognizer()
    }

    private fun launchDialog(id: String, lang: String): Boolean {
        val intent = buildIntent(activity, lang).putExtra(RecognizerIntent.EXTRA_PROMPT, "请说话…")
        if (intent.resolveActivity(activity.packageManager) == null) return false
        return try {
            dialogId = id
            dialogAt = SystemClock.elapsedRealtime()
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

    // ─── Engines ────────────────────────────────────────────────────────────
    /** Recognition services another app may bind (declared in the manifest's queries). */
    private fun installed(): List<ComponentName> = try {
        @Suppress("DEPRECATION")
        activity.packageManager.queryIntentServices(Intent(RecognitionService.SERVICE_INTERFACE), 0).mapNotNull { it.serviceInfo }
            .filter { it.exported && (it.permission.isNullOrEmpty() || activity.checkSelfPermission(it.permission) == PackageManager.PERMISSION_GRANTED) }
            .map { ComponentName(it.packageName, it.name) }
    } catch (_: Exception) { emptyList() }

    /** What the system would use. The setting may name an engine that is not installed (any more). */
    private fun systemChoice(): ComponentName? = try {
        Settings.Secure.getString(activity.contentResolver, "voice_recognition_service")?.let { ComponentName.unflattenFromString(it) }
    } catch (_: Exception) { null }

    private fun engines(): List<Engine> {
        val services = installed().associateBy { it.flattenToString() }
        val keys = services.keys.toMutableList()
        if (Build.VERSION.SDK_INT >= 31 && try { SpeechRecognizer.isOnDeviceRecognitionAvailable(activity) } catch (_: Exception) { false }) keys.add(ON_DEVICE)
        val worked = prefs.getString(WORKED, null)
        val order = VoiceLogic.engineOrder(keys, systemChoice()?.flattenToString(), worked, broken)
            .ifEmpty { broken.clear(); VoiceLogic.engineOrder(keys, systemChoice()?.flattenToString(), worked, broken) }
        return order.map { key -> services[key].let { Engine(key, it, it?.let(::label) ?: "手机自带的离线识别") } }
    }

    private fun label(component: ComponentName): String = try {
        val pm = activity.packageManager
        pm.getApplicationLabel(pm.getApplicationInfo(component.packageName, 0)).toString().take(40)
    } catch (_: Exception) { component.packageName }

    private fun create(engine: Engine): SpeechRecognizer =
        if (engine.component != null) SpeechRecognizer.createSpeechRecognizer(activity, engine.component)
        else if (Build.VERSION.SDK_INT >= 31) SpeechRecognizer.createOnDeviceSpeechRecognizer(activity)
        else error("没有离线识别")

    companion object {
        private const val ON_DEVICE = "on-device"
        /** Settings key: the engine that last turned speech into text. */
        private const val WORKED = "voiceEngine"
        // Binding an engine that has to be started takes a moment; one that works answers well within this.
        private const val START_TIMEOUT_MS = 3000L
        private const val STOP_TIMEOUT_MS = 4500L
        private const val DIALOG_STUB_MS = 900L

        private fun buildIntent(context: Context, language: String): Intent =
            Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
                putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
                putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true)
                putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1)
                putExtra(RecognizerIntent.EXTRA_CALLING_PACKAGE, context.packageName)
                if (language.isNotEmpty()) {
                    putExtra(RecognizerIntent.EXTRA_LANGUAGE, language)
                    putExtra(RecognizerIntent.EXTRA_LANGUAGE_PREFERENCE, language)
                }
                putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_COMPLETE_SILENCE_LENGTH_MILLIS, 4000L)
                putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_POSSIBLY_COMPLETE_SILENCE_LENGTH_MILLIS, 3000L)
            }
    }
}
