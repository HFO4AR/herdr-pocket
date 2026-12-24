package dev.herdr.pocket

import com.jcraft.jsch.*
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.security.MessageDigest
import java.util.Base64

data class Endpoint(val host: String, val port: Int, val user: String)
class UntrustedHost(val key: String, val fingerprint: String, val type: String = "") : Exception("请核对服务器指纹") {
    /** Which login of the route showed this key (0 = first; the device is the last). */
    var hop = 0
}
/** The server shows a different key than the pinned one; never accepted automatically. */
class HostKeyChanged(val fingerprint: String = "", val previous: String = "", val type: String = "") :
    Exception("电脑的 SSH 指纹和上次信任的不一样，已拒绝连接。先在电脑上核对，确认没问题再重新信任。") {
    var hop = 0
}

/** "SHA256:…" as printed by `ssh-keygen -lf`, for a base64 public-key blob. */
fun sshFingerprint(blob: ByteArray): String =
    "SHA256:" + Base64.getEncoder().withoutPadding().encodeToString(MessageDigest.getInstance("SHA-256").digest(blob))
/** The algorithm name at the start of an SSH public-key blob, e.g. "ssh-ed25519". */
fun sshKeyType(blob: ByteArray): String {
    if (blob.size < 4) return ""
    val n = ((blob[0].toInt() and 255) shl 24) or ((blob[1].toInt() and 255) shl 16) or ((blob[2].toInt() and 255) shl 8) or (blob[3].toInt() and 255)
    return if (n in 1..64 && blob.size >= 4 + n) String(blob, 4, n, Charsets.US_ASCII) else ""
}
/**
 * The request never reached the host (no exec channel was started), so it is safe to send again.
 * [generation] identifies the SSH session it failed on, so concurrent failures trigger one reconnect.
 */
class NotSent(val generation: Long, val sessionDown: Boolean, cause: Exception) : Exception("SSH 通道没建立起来，请求还没发出去", cause)

/**
 * SSH is the only transport. Passwords never enter preferences or logs.
 *
 * Thread-safety: requests run on several threads at once. Each request pins the session it
 * started on ([acquire]/[release]); a reconnect swaps in a new session and either drops the old
 * one immediately (it is believed dead) or lets in-flight requests on it finish first.
 */
class SshTransport : AutoCloseable {
    @Volatile private var session: Session? = null
    @Volatile var generation = 0L
        private set
    @Volatile private var home = ""
    @Volatile private var bridgePath = ""
    private val inflight = HashMap<Session, Int>() // guarded by this
    private val retiring = HashSet<Session>() // guarded by this
    /** Jump-host sessions that carry each device session, in connection order. Guarded by this. */
    private val carriers = HashMap<Session, List<Session>>()
    /** Every SSH login this transport started (main sessions, reconnects, key probes): for 反馈问题 counts. */
    val logins = java.util.concurrent.atomic.AtomicInteger()

    /**
     * Opens a new session. With [keepOld] the current session stays usable until the new one is
     * authenticated, and requests still running on it are allowed to finish (make-before-break).
     * Without it every existing session is dropped first.
     * With [identity] the login uses that key (public-key auth only) and [password] is ignored;
     * the key bytes are only handed to JSch for this handshake (the caller wipes them).
     * [jumps]: jump hosts to pass through first, in order (see [JumpHosts]); key hops use [identity]
     * too, and then [targetKey] says whether the device itself logs in with it.
     */
    fun connect(endpoint: Endpoint, password: String, pinnedKey: String?, progress: (String) -> Unit = {}, keepOld: Boolean = false, identity: KeyMaterial? = null,
                jumps: List<Hop> = emptyList(), targetKey: Boolean = identity != null) {
        if (!keepOld) close()
        val (chain, path) = handshake(jumps + Hop(endpoint, password, targetKey, pinnedKey), progress, identity, home = true)
        val candidate = chain.last()
        val old = synchronized(this) {
            val previous = session
            session = candidate; home = path; generation++
            if (chain.size > 1) carriers[candidate] = chain.dropLast(1)
            previous
        }
        // An interactive shell belongs to the session it was opened on; it is never moved.
        shells.values.forEach { it.close() }; shells.clear(); plainShell = null
        if (old != null) retire(old, graceful = keepOld)
    }

    /** Logs in once with [identity] on a separate session and closes it: does the computer accept this key? */
    fun probeKey(endpoint: Endpoint, pinnedKey: String, identity: KeyMaterial, jumps: List<Hop> = emptyList()) {
        handshake(jumps + Hop(endpoint, "", true, pinnedKey), {}, identity, home = false).first.asReversed().forEach { it.disconnect() }
    }

    /**
     * Logs in to every hop of [route] in order: the first over TCP from the phone, each next one
     * through a direct-tcpip channel of the previous session ([HopProxy]). Every hop checks its own
     * pinned host key; a failure closes what was opened (newest first) and names the hop. Returns
     * all sessions (the device's last) and, with [home], the device's home folder.
     */
    private fun handshake(route: List<Hop>, progress: (String) -> Unit, identity: KeyMaterial?, home: Boolean): Pair<List<Session>, String> {
        SshIdentity.bc()
        val opened = ArrayList<Session>()
        try {
            for ((i, hop) in route.withIndex()) {
                val last = i == route.lastIndex
                if (route.size > 1) progress(if (last) "正在经跳板机连 ${hop.endpoint.host}…" else "正在连跳板机 ${hop.endpoint.host}（第 ${i + 1} 跳）…")
                val via = opened.lastOrNull()
                try { opened.add(login(hop, if (hop.useKey) identity else null, via, if (last) progress else { _ -> })) }
                catch (e: Exception) {
                    if (e is UntrustedHost) { e.hop = i; throw e }
                    if (e is HostKeyChanged) { e.hop = i; throw e }
                    if (route.size == 1) throw e
                    val forward = generateSequence<Throwable>(e) { it.cause }.any { it is HopProxy.ForwardRefused }
                    throw HopFailed(i, route.size, hop.endpoint, hop.useKey, forward, route.getOrNull(i - 1)?.endpoint, e)
                }
            }
            val target = opened.last()
            if (!home) return opened to ""
            progress("SSH 身份验证成功，正在读取远端目录…")
            val sftp = target.openChannel("sftp") as ChannelSftp
            return opened to try { sftp.connect(10000); sftp.realpath(".") } finally { sftp.disconnect() }
        } catch (e: Exception) {
            opened.asReversed().forEach { it.disconnect() }
            throw e
        }
    }

    /** One SSH login, straight from the phone or (with [via]) through the previous hop's session. */
    private fun login(hop: Hop, identity: KeyMaterial?, via: Session?, progress: (String) -> Unit): Session {
        val endpoint = hop.endpoint; val password = hop.password; val pinnedKey = hop.pinnedKey
        check(!hop.useKey || identity != null) { "还没有登录密钥" }
        var pending: Exception? = null
        val jsch = JSch()
        jsch.setHostKeyRepository(object : HostKeyRepository {
            override fun check(host: String, key: ByteArray): Int {
                val encoded = Base64.getEncoder().encodeToString(key)
                if (pinnedKey == encoded) return HostKeyRepository.OK
                if (pinnedKey != null) {
                    val before = try { sshFingerprint(Base64.getDecoder().decode(pinnedKey)) } catch (_: Exception) { "" }
                    pending = HostKeyChanged(sshFingerprint(key), before, sshKeyType(key))
                    return HostKeyRepository.CHANGED
                }
                pending = UntrustedHost(encoded, sshFingerprint(key), sshKeyType(key))
                return HostKeyRepository.NOT_INCLUDED
            }
            override fun add(hostkey: HostKey, ui: UserInfo?) = Unit
            override fun remove(host: String?, type: String?) = Unit
            override fun remove(host: String?, type: String?, key: ByteArray?) = Unit
            override fun getKnownHostsRepositoryID() = "Herdr Pocket pinned keys"
            override fun getHostKey(): Array<HostKey> = emptyArray()
            override fun getHostKey(host: String?, type: String?): Array<HostKey> = emptyArray()
        })
        val candidate = jsch.getSession(endpoint.user, endpoint.host, endpoint.port)
        logins.incrementAndGet()
        if (identity != null) {
            // JSch parses a copy; our bytes are wiped by the caller, JSch's copy by removeAllIdentity below.
            jsch.addIdentity("herdr-pocket", identity.prv.copyOf(), identity.pub.copyOf(), null)
            candidate.setConfig("PreferredAuthentications", "publickey")
        } else {
            candidate.setPassword(password)
            candidate.setConfig("PreferredAuthentications", "password")
        }
        candidate.setConfig("StrictHostKeyChecking", "yes")
        // JSch only sends a keepalive when a socket read times out, and setServerAliveInterval
        // also sets that read timeout. Setting `timeout` afterwards (as before) silently moved the
        // keepalive to 30 s; JSch's default ServerAliveCountMax of 1 then dropped the session after
        // one unanswered keepalive. Over mobile data + frp a 30 s stall is normal, so tolerate
        // 4 missed replies (~75 s); dead sessions are caught sooner when a channel fails to open.
        candidate.serverAliveInterval = KEEPALIVE_MS
        candidate.serverAliveCountMax = KEEPALIVE_MISSES
        // Through a jump host: the TCP connection is a channel of the previous session, no agent forwarding.
        if (via != null) candidate.setProxy(HopProxy(via, KEEPALIVE_MS))
        return try {
            progress(if (identity != null) "正在建立 SSH 连接，用密钥验证身份…" else "正在建立 SSH 连接并验证身份…")
            candidate.connect(15000)
            candidate
        } catch (e: Exception) {
            candidate.disconnect()
            throw pending ?: e
        } finally {
            // Authentication is over either way; the parsed key is not kept with the session.
            try { jsch.removeAllIdentity() } catch (_: Exception) { }
        }
    }

    /**
     * Adds [line] to ~/.ssh/authorized_keys over SFTP: creates ~/.ssh (0700) if missing, appends one
     * line (no duplicates: the same key type and blob already present means nothing is written), a new
     * file gets 0600; an existing ~/.ssh or file only loses group/other write bits (sshd refuses those).
     * Nothing else is read or changed. Returns true when the line was appended.
     */
    fun installAuthorizedKey(line: String): Boolean {
        val (ssh, gen) = acquire()
        try {
            if (!ssh.isConnected) throw NotSent(gen, true, IllegalStateException("SSH 已断开"))
            val sftp = ssh.openChannel("sftp") as ChannelSftp
            try {
                sftp.connect(10000)
                val dir = "$home/.ssh"
                val dirStat = try { sftp.stat(dir) } catch (e: SftpException) { if (e.id != ChannelSftp.SSH_FX_NO_SUCH_FILE) throw e; null }
                if (dirStat == null) { sftp.mkdir(dir); sftp.chmod(448, dir) }
                else {
                    check(dirStat.isDir) { "~/.ssh 不是文件夹，没有改动" }
                    if ((dirStat.permissions and GROUP_OTHER_WRITE) != 0) sftp.chmod((dirStat.permissions and 0x1ff) and GROUP_OTHER_WRITE.inv(), dir)
                }
                val path = "$dir/authorized_keys"
                val stat = try { sftp.stat(path) } catch (e: SftpException) { if (e.id != ChannelSftp.SSH_FX_NO_SUCH_FILE) throw e; null }
                if (stat != null) {
                    check(stat.isReg) { "~/.ssh/authorized_keys 不是普通文件，没有改动" }
                    check(stat.size <= 1_000_000) { "~/.ssh/authorized_keys 太大了，没有改动" }
                }
                val existing = if (stat == null) null else sftp.get(path).use { String(it.readBytes(), Charsets.UTF_8) }
                val append = AuthorizedKeys.toAppend(existing, line) ?: return false
                if (stat == null) {
                    sftp.put(append.byteInputStream(), path, ChannelSftp.OVERWRITE)
                    sftp.chmod(384, path)
                } else {
                    sftp.put(append.byteInputStream(), path, ChannelSftp.APPEND)
                    if ((stat.permissions and GROUP_OTHER_WRITE) != 0) sftp.chmod((stat.permissions and 0x1ff) and GROUP_OTHER_WRITE.inv(), path)
                }
                val after = sftp.get(path).use { String(it.readBytes(), Charsets.UTF_8) }
                check(AuthorizedKeys.toAppend(after, line) == null) { "写完再读，没找到这一行" }
                return true
            } finally { sftp.disconnect() }
        } finally { release(ssh) }
    }
    fun install(bytes: ByteArray) {
        val ssh = session ?: error("尚未连接")
        val sftp = ssh.openChannel("sftp") as ChannelSftp
        try {
            sftp.connect(10000)
            val folder = "$home/.herdr-pocket"
            try { sftp.stat(folder) } catch (e: SftpException) {
                if (e.id != ChannelSftp.SSH_FX_NO_SUCH_FILE) throw e
                sftp.mkdir(folder)
            }
            sftp.chmod(448, folder)
            // Content-addressed deployment: no overwrite of another version's bridge.
            val path = "$folder/${bridgeName(bytes)}"
            val temp = "$path.${java.util.UUID.randomUUID()}.tmp"
            sftp.put(bytes.inputStream(), temp)
            sftp.chmod(384, temp)
            val actual = sftp.get(temp).use { it.readBytes() }
            check(actual.contentEquals(bytes)) { "桥接程序校验失败" }
            try {
                sftp.stat(path)
                check(sftp.get(path).use { it.readBytes() }.contentEquals(bytes)) { "已有桥接程序内容不符，拒绝执行" }
                sftp.rm(temp)
            } catch (e: SftpException) {
                if (e.id != ChannelSftp.SSH_FX_NO_SUCH_FILE) throw e
                sftp.rename(temp, path)
            }
            bridgePath = path
        } finally { sftp.disconnect() }
        warm()
    }
    /**
     * Uploads a prepared picture to ~/.herdr-pocket/uploads/<day>/<sha256>.<ext> plus a small
     * <sha256>.thumb.jpg (folders 0700, files 0600). Content-addressed, so a retry after an unknown
     * outcome just finds or rewrites the same file; it is not a mutation of any agent. The bridge
     * re-checks the hash before the picture is put into a prompt.
     */
    fun upload(picture: Prepared, day: String): JSONObject {
        val (ssh, gen) = acquire()
        try {
            if (!ssh.isConnected) throw NotSent(gen, true, IllegalStateException("SSH 已断开"))
            val sftp = try { ssh.openChannel("sftp") as ChannelSftp } catch (e: JSchException) { throw NotSent(gen, !ssh.isConnected, e) }
            try {
                try { sftp.connect(10000) } catch (e: JSchException) { throw NotSent(gen, !ssh.isConnected, e) }
                var folder = home
                for (part in listOf(".herdr-pocket", "uploads", day)) {
                    folder = "$folder/$part"
                    try { sftp.lstat(folder) } catch (e: SftpException) {
                        if (e.id != ChannelSftp.SSH_FX_NO_SUCH_FILE) throw e
                        sftp.mkdir(folder)
                    }
                    check(sftp.lstat(folder).isDir) { "上传目录异常：$part 不是普通文件夹" }
                    sftp.chmod(448, folder)
                }
                val name = "${picture.sha256}.${picture.ext}"
                put(sftp, "$folder/$name", picture.bytes)
                put(sftp, "$folder/${picture.sha256}.thumb.jpg", picture.thumb)
                return JSONObject().put("name", "$day/$name").put("sha256", picture.sha256).put("bytes", picture.size)
            } finally { sftp.disconnect() }
        } finally { release(ssh) }
    }
    private fun put(sftp: ChannelSftp, path: String, bytes: ByteArray) {
        val existing = try { sftp.lstat(path) } catch (e: SftpException) { if (e.id != ChannelSftp.SSH_FX_NO_SUCH_FILE) throw e; null }
        if (existing != null && existing.isReg && existing.size == bytes.size.toLong()) return
        if (existing != null) sftp.rm(path)
        val temp = "$path.${java.util.UUID.randomUUID()}.tmp"
        sftp.put(bytes.inputStream(), temp)
        sftp.chmod(384, temp)
        check(sftp.lstat(temp).size == bytes.size.toLong()) { "图片上传不完整" }
        sftp.rename(temp, path)
    }
    /**
     * Streams a picked file to ~/.herdr-pocket/uploads/<day>/<first 16 hex of sha256>/<name>
     * (folders 0700, file 0600), hashing on the way: it is written to a hidden temporary name in the
     * day folder and moved into its folder once the hash is known. The same content and name land
     * on the same path, so a retry after an unknown outcome is harmless. No agent is touched; the
     * bridge re-hashes the file before it is named in a prompt.
     */
    fun uploadFile(open: () -> java.io.InputStream, name: String, day: String, progress: (Long) -> Unit): JSONObject {
        val (ssh, gen) = acquire()
        try {
            if (!ssh.isConnected) throw NotSent(gen, true, IllegalStateException("SSH 已断开"))
            val sftp = try { ssh.openChannel("sftp") as ChannelSftp } catch (e: JSchException) { throw NotSent(gen, !ssh.isConnected, e) }
            try {
                try { sftp.connect(10000) } catch (e: JSchException) { throw NotSent(gen, !ssh.isConnected, e) }
                val dayFolder = folder(sftp, home, listOf(".herdr-pocket", "uploads", day))
                val temp = "$dayFolder/.${java.util.UUID.randomUUID().toString().replace("-", "")}.part"
                try {
                    val hashing = open().use { raw -> FileAttach.Hashing(raw, progress).also { sftp.put(it, temp) } }
                    sftp.chmod(384, temp)
                    check(sftp.lstat(temp).size == hashing.count) { "文件上传不完整" }
                    val sha = hashing.hex()
                    val target = "${folder(sftp, dayFolder, listOf(sha.take(16)))}/$name"
                    val existing = try { sftp.lstat(target) } catch (e: SftpException) { if (e.id != ChannelSftp.SSH_FX_NO_SUCH_FILE) throw e; null }
                    if (existing != null && existing.isReg && existing.size == hashing.count) sftp.rm(temp)
                    else {
                        // A leftover broken copy of the same content and name; anything else is not ours to replace.
                        if (existing != null) { check(existing.isReg) { "上传目录里有同名的文件夹或链接" }; sftp.rm(target) }
                        sftp.rename(temp, target)
                    }
                    return JSONObject().put("name", "$day/${sha.take(16)}/$name").put("sha256", sha).put("size", hashing.count)
                } catch (e: Exception) {
                    try { sftp.rm(temp) } catch (_: Exception) {}
                    // JSch wraps errors raised while reading the source (too big, unreadable).
                    throw (e.cause as? IllegalStateException)?.takeIf { e is SftpException } ?: e
                }
            } finally { sftp.disconnect() }
        } finally { release(ssh) }
    }
    /**
     * One SFTP channel on the current session for the 文件 screen ([RemoteFiles], [Transfers]); [block]
     * gets the channel and the home folder. A channel that does not open is [NotSent] (nothing reached
     * the computer), so the caller may reconnect and try again; [block] itself never runs twice.
     * The session stays pinned while [block] runs, so a make-before-break reconnect lets a long
     * transfer finish on the old session.
     */
    fun <T> sftp(block: (ChannelSftp, String) -> T): T {
        val (ssh, gen) = acquire()
        try {
            if (!ssh.isConnected) throw NotSent(gen, true, IllegalStateException("SSH 已断开"))
            val sftp = try { ssh.openChannel("sftp") as ChannelSftp } catch (e: JSchException) { throw NotSent(gen, !ssh.isConnected, e) }
            try {
                try { sftp.connect(10000) } catch (e: JSchException) { throw NotSent(gen, !ssh.isConnected, e) }
                return block(sftp, home)
            } finally { sftp.disconnect() }
        } finally { release(ssh) }
    }
    /** Creates or checks each folder below [base] as a real folder (not a link), 0700. */
    private fun folder(sftp: ChannelSftp, base: String, parts: List<String>): String {
        var path = base
        for (part in parts) {
            path = "$path/$part"
            try { sftp.lstat(path) } catch (e: SftpException) {
                if (e.id != ChannelSftp.SSH_FX_NO_SUCH_FILE) throw e
                sftp.mkdir(path)
            }
            check(sftp.lstat(path).isDir) { "上传目录异常：$part 不是普通文件夹" }
            sftp.chmod(448, path)
        }
        return path
    }
    /** True when ~/.herdr-pocket already holds some other bridge version (the app was updated). */
    fun hasOtherBridge(bytes: ByteArray): Boolean {
        val ssh = session ?: return false
        val sftp = ssh.openChannel("sftp") as ChannelSftp
        return try {
            sftp.connect(10000)
            val mine = bridgeName(bytes)
            sftp.ls("$home/.herdr-pocket").any { val n = (it as ChannelSftp.LsEntry).filename; n.startsWith("bridge-") && n.endsWith(".py") && n != mine }
        } catch (_: Exception) { false } finally { sftp.disconnect() }
    }
    fun useBundled(bytes: ByteArray) { bridgePath = "$home/.herdr-pocket/${bridgeName(bytes)}"; warm() }
    private fun bridgeName(bytes: ByteArray) = "bridge-" + MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) } + ".py"
    fun isConnected() = session?.isConnected == true

    /**
     * Cheap liveness check on the current session: opens one exec channel (`true`) and closes it.
     * One round trip, no new login. False when the channel does not open within [timeoutMs].
     */
    fun ping(timeoutMs: Int): Boolean {
        val (ssh, _) = try { acquire() } catch (_: NotSent) { return false }
        try {
            if (!ssh.isConnected) return false
            val channel = ssh.openChannel("exec") as ChannelExec
            return try { channel.setCommand("true"); channel.connect(timeoutMs); true }
            catch (_: Exception) { false } finally { channel.disconnect() }
        } catch (_: Exception) { return false } finally { release(ssh) }
    }
    /** True while an interactive shell is open; it would not survive a reconnect. */
    fun hasShell() = shells.isNotEmpty()
    /** Instrumented tests only: drop the TCP session as a network loss would. */
    internal fun simulateDrop() { session?.disconnect() }

    private fun acquire(): Pair<Session, Long> = synchronized(this) {
        // Null only while another thread is replacing the session; nothing has been sent.
        val ssh = session ?: throw NotSent(generation, true, IllegalStateException("尚未连接"))
        inflight[ssh] = (inflight[ssh] ?: 0) + 1
        ssh to generation
    }
    private fun release(ssh: Session) {
        val drop = synchronized(this) {
            val left = (inflight[ssh] ?: 1) - 1
            if (left <= 0) inflight.remove(ssh) else inflight[ssh] = left
            left <= 0 && retiring.remove(ssh)
        }
        if (drop) drop(ssh)
    }
    private fun retire(ssh: Session, graceful: Boolean) {
        val now = synchronized(this) { if (graceful && (inflight[ssh] ?: 0) > 0) { retiring.add(ssh); false } else true }
        if (now) drop(ssh)
    }
    /** Closes a device session, then the jump-host sessions under it, newest first. */
    private fun drop(ssh: Session) {
        val under = synchronized(this) { carriers.remove(ssh) }.orEmpty()
        ssh.disconnect()
        under.asReversed().forEach { it.disconnect() }
    }

    fun request(value: JSONObject, waitMs: Long = 0L): JSONObject {
        val (ssh, gen) = acquire()
        try { return exec(ssh, gen, value, waitMs) } finally { release(ssh) }
    }

    private fun exec(ssh: Session, gen: Long, value: JSONObject, waitMs: Long = 0L): JSONObject {
        if (!ssh.isConnected) throw NotSent(gen, true, IllegalStateException("SSH 已断开"))
        val raw = value.put("v", 1).toString().toByteArray(Charsets.UTF_8)
        val wait = maxOf(35_000L, waitMs)
        val reply = viaWorker(ssh, gen, value.optString("op"), raw, wait) ?: oneShot(ssh, gen, raw, wait)
        val result = JSONObject(String(reply, Charsets.UTF_8))
        check(result.optBoolean("ok")) { result.optString("error", "请求失败") }
        return result.getJSONObject("data")
    }

    // ─── Resident bridge ────────────────────────────────────────────────────
    // One `python3 <bridge> --serve` per SSH session (BridgeWorker): a request is then one round trip,
    // without a new channel and a new Python each time. Started in the background after the login;
    // until it is ready, and whenever it is gone, requests run as one process each ([oneShot]).
    private class Resident(val session: Session) { @Volatile var worker: BridgeWorker? = null; @Volatile var startedAt: Long? = null }
    private var resident: Resident? = null // guarded by this

    /** Starts the resident bridge for the current session (a bridge file was just named or installed). */
    private fun warm() {
        val ssh = synchronized(this) { resident = null; session } ?: return
        startWorker(ssh)
    }

    /** The ready worker of [ssh]; null while there is none (one is then started, at most every 30 s). */
    private fun workerOf(ssh: Session): BridgeWorker? {
        val slot = synchronized(this) { resident?.takeIf { it.session === ssh } }
        slot?.worker?.let { if (it.usable) return it }
        startWorker(ssh)
        return null
    }

    private fun startWorker(ssh: Session) {
        val path = bridgePath
        if (path.isEmpty()) return
        val slot = synchronized(this) {
            if (session !== ssh) return
            val current = resident?.takeIf { it.session === ssh } ?: Resident(ssh).also { resident = it }
            if (current.worker?.usable == true) return
            // Not twice at once, and not again right after one that did not come up or did not last.
            current.startedAt?.let { if (System.nanoTime() - it < WORKER_RETRY_NS) return }
            current.worker = null; current.startedAt = System.nanoTime()
            current
        }
        Thread({
            var channel: ChannelExec? = null
            try {
                val worker = BridgeWorker()
                channel = ssh.openChannel("exec") as ChannelExec
                channel.setCommand("python3 " + quote(path) + " --serve")
                channel.setOutputStream(worker.sink)
                channel.setErrStream(object : java.io.OutputStream() { override fun write(b: Int) = Unit; override fun write(b: ByteArray, off: Int, len: Int) = Unit })
                worker.attach(channel.outputStream)
                channel.connect(OPEN_TIMEOUT_MS)
                if (worker.awaitReady(WORKER_READY_MS)) slot.worker = worker else channel.disconnect()
            } catch (_: Exception) { try { channel?.disconnect() } catch (_: Exception) { } }
        }, "pocket-bridge-start").apply { isDaemon = true; start() }
    }

    /** Null when the request was not handled there and may run as a process of its own. */
    private fun viaWorker(ssh: Session, gen: Long, op: String, raw: ByteArray, waitMs: Long): ByteArray? {
        if (op in BridgeWorker.OWN_CHANNEL || raw.size > BridgeWorker.MAX_REQUEST) return null
        val worker = workerOf(ssh) ?: return null
        val readOnly = op in BridgeWorker.READ_ONLY
        try { return worker.call(raw, readOnly, waitMs) }
        catch (e: BridgeWorker.Gone) {
            check(!e.sent || readOnly) { "请求发出后连接断了，结果未知。先刷新看看，别直接重发。" }
            // Silence means the link; a worker that merely left (idle, killed) says nothing about it.
            if (e.silent || !ssh.isConnected) throw NotSent(gen, true, e)
            return null
        }
    }

    private fun oneShot(ssh: Session, gen: Long, raw: ByteArray, waitMs: Long): ByteArray {
        val err = ByteArrayOutputStream()
        // JSch sends the exec request first and starts streaming stdin only once the server has
        // accepted it, so any failure in openChannel/connect means the request never left.
        val channel = try { ssh.openChannel("exec") as ChannelExec } catch (e: JSchException) { throw NotSent(gen, !ssh.isConnected, e) }
        channel.setCommand("python3 " + quote(bridgePath))
        channel.setInputStream((raw + '\n'.code.toByte()).inputStream())
        channel.setErrStream(err)
        val output = channel.inputStream
        try {
            try { channel.connect(OPEN_TIMEOUT_MS) } catch (e: JSchException) { throw NotSent(gen, !ssh.isConnected, e) }
            val buffer = ByteArrayOutputStream()
            val chunk = ByteArray(8192)
            val deadline = System.nanoTime() + waitMs * 1_000_000L
            while (true) {
                while (output.available() > 0) {
                    val n = output.read(chunk)
                    if (n < 0) break
                    buffer.write(chunk, 0, n)
                    check(buffer.size() <= 2_000_000) { "服务器响应过大" }
                }
                if (channel.isClosed && output.available() == 0) break
                check(System.nanoTime() < deadline) { "等了 ${waitMs / 1000} 秒还没有回应；请求已经发出，结果未知。先刷新看看，别直接重发。" }
                Thread.sleep(10)
            }
            // Closed without an exit status: the connection died after the request was sent.
            check(channel.exitStatus != -1 || ssh.isConnected) { "请求发出后连接断了，结果未知。先刷新看看，别直接重发。" }
            if (channel.exitStatus != 0) throw ConnectErrors.command(channel.exitStatus, err.toString("UTF-8"))
            return buffer.toByteArray()
        } finally { channel.disconnect() }
    }
    // Open PTYs by id: at most one plain shell (the 终端 tab's SSH shell) and a few live tmux attaches.
    private val shells = java.util.concurrent.ConcurrentHashMap<String, ShellTerminal>()
    @Volatile private var plainShell: String? = null
    /** Called with a terminal id when its output arrives after an armed read (ShellTerminal.read). */
    @Volatile var onShellData: ((String) -> Unit)? = null
    fun terminal(op: String, req: JSONObject): JSONObject {
        val ssh = session ?: error("尚未连接")
        check(ssh.isConnected) { "SSH 已断开，请重新连接；未重发输入" }
        if (op == "shellOpen") {
            val attach = req.optJSONObject("attach")
            val wake: (String) -> Unit = { id -> onShellData?.invoke(id) }
            if (attach == null) {
                check(plainShell?.let { shells.containsKey(it) } != true) { "已有 SSH 终端，请先关闭或返回原终端" }
                val opened = ShellTerminal(ssh.openChannel("shell") as ChannelShell, req.optInt("cols", 80), req.optInt("rows", 24), wake)
                shells[opened.id] = opened; plainShell = opened.id
                return JSONObject().put("id", opened.id)
            }
            check(shells.size < MAX_TERMINALS) { "手机上开着的终端太多了，先关掉几个" }
            val channel = ssh.openChannel("exec") as ChannelExec
            channel.setCommand(attachCommand(attach))
            val opened = ShellTerminal(channel, req.optInt("cols", 80), req.optInt("rows", 24), wake)
            shells[opened.id] = opened
            return JSONObject().put("id", opened.id)
        }
        val id = req.getString("terminalId")
        val current = shells[id] ?: error(if (id == plainShell) "SSH 终端已结束（连接断开后会重建连接，但不会恢复旧 shell），请重新打开" else "终端已更换或已关闭，拒绝旧页面输入")
        when (op) {
            "shellRead" -> return current.read(req.getLong("cursor"), req.optBoolean("wait", false))
            "shellWrite" -> current.write(req.getLong("sequence"), req.getString("text"))
            "shellResize" -> current.resize(req.getInt("cols"), req.getInt("rows"))
            "shellClose" -> { current.close(); shells.remove(id); if (plainShell == id) plainShell = null }
            else -> error("不支持的终端操作")
        }
        return JSONObject()
    }
    /**
     * The one command a live tmux attach runs: the installed bridge, which re-checks the pane's identity
     * against its live tmux server and only then execs `tmux attach-session` (pocket_bridge.tmux_attach_main).
     * Target and identity are checked here too (pane id `%N` or `%N@<12 hex>`, 64-hex identity) and quoted.
     */
    private fun attachCommand(attach: JSONObject): String {
        val target = attach.optString("target"); val identity = attach.optString("identity")
        require(Regex("%\\d{1,9}(@[0-9a-f]{12})?").matches(target)) { "tmux 窗格编号不对" }
        require(Regex("[0-9a-f]{64}").matches(identity)) { "tmux 窗格标识不对" }
        check(bridgePath.isNotEmpty()) { "桥接程序还没装好" }
        return "python3 " + quote(bridgePath) + " --tmux-attach " + quote(target) + " " + quote(identity) +
            if (attach.optBoolean("readOnly", false)) " --read-only" else ""
    }
    override fun close() {
        shells.values.forEach { it.close() }; shells.clear(); plainShell = null
        val all = synchronized(this) {
            val list = retiring.toMutableList().also { list -> session?.let { list.add(it) } }
            retiring.clear(); session = null; resident = null
            list
        }
        all.forEach { drop(it) }
    }
    private fun quote(value: String) = "'" + value.replace("'", "'\"'\"'") + "'"

    private companion object {
        const val GROUP_OTHER_WRITE = 18 // 0o022
        const val KEEPALIVE_MS = 15_000
        const val KEEPALIVE_MISSES = 4
        // One round trip on a healthy link; longer means the session is most likely dead.
        const val OPEN_TIMEOUT_MS = 8_000
        // The SSH shell plus a few live tmux attaches; every one is a channel on the same session.
        const val MAX_TERMINALS = 4
        // Python has to start and compile the bridge once.
        const val WORKER_READY_MS = 20_000L
        const val WORKER_RETRY_NS = 30_000_000_000L
    }
}
