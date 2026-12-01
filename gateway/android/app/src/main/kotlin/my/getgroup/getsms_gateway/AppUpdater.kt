package my.getgroup.getsms_gateway

import android.annotation.SuppressLint
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInfo
import android.content.pm.PackageInstaller
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest

/**
 * In-app updates: downloads the Gateway APK the server offers, checks its
 * SHA-256, and hands it to Android's PackageInstaller as an update of this app.
 *
 * Android installs it only if it is signed with the same key as this app, so
 * a download can never replace the app with something else. From Android 12,
 * once this app has installed an update itself, later ones need no tap
 * (USER_ACTION_NOT_REQUIRED); before that, and on older Android, Android asks
 * and [UpdateReceiver] brings up its "Update this app?" screen, or a
 * notification to tap when the app is in the background.
 *
 * After the update Android restarts the app (MY_PACKAGE_REPLACED), and
 * [GatewayWatchdog] turns the gateway back on if it was left on.
 */
object AppUpdater {
    private const val MAX_BYTES = 300L * 1024 * 1024
    private val main = Handler(Looper.getMainLooper())

    fun versionCode(context: Context): Long {
        val info = context.packageManager.getPackageInfo(context.packageName, 0)
        @Suppress("DEPRECATION")
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) info.longVersionCode else info.versionCode.toLong()
    }

    /** SHA-256 (lower-case hex) of each certificate that signs [info]; empty when Android does not say. */
    @Suppress("DEPRECATION")
    private fun certs(info: PackageInfo?): Set<String> {
        if (info == null) return emptySet()
        val sigs = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            val si = info.signingInfo ?: return emptySet()
            if (si.hasMultipleSigners()) si.apkContentsSigners else si.signingCertificateHistory
        } else {
            info.signatures
        } ?: return emptySet()
        val md = MessageDigest.getInstance("SHA-256")
        return sigs.map { s -> md.digest(s.toByteArray()).joinToString("") { "%02x".format(it) } }.toSet()
    }

    @Suppress("DEPRECATION")
    private val sigFlags: Int
        get() = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            PackageManager.GET_SIGNING_CERTIFICATES
        } else {
            PackageManager.GET_SIGNATURES
        }

    /** This app's signing certificates (the server compares them with the APK on /app). */
    fun ownCerts(context: Context): Set<String> =
        certs(context.packageManager.getPackageInfo(context.packageName, sigFlags))

    /** Whether "Install unknown apps" is allowed for this app. */
    fun canInstall(context: Context): Boolean =
        Build.VERSION.SDK_INT < Build.VERSION_CODES.O || context.packageManager.canRequestPackageInstalls()

    fun openInstallSettings(context: Context) {
        val intent = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${context.packageName}"))
        } else {
            Intent(Settings.ACTION_SECURITY_SETTINGS)
        }
        context.startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
    }

    /** Calls [done] on the main thread with (status, error): installing, needs_permission or failed. */
    fun install(context: Context, url: String, sha256: String, done: (String, String?) -> Unit) {
        val app = context.applicationContext
        if (!canInstall(app)) {
            done("needs_permission", null)
            return
        }
        Thread {
            val result = try {
                val apk = download(app, url, sha256.lowercase())
                val mismatch = signatureMismatch(app, apk)
                if (mismatch != null) {
                    apk.delete()
                    "signature_mismatch" to mismatch
                } else {
                    commit(app, apk)
                    "installing" to null
                }
            } catch (e: Exception) {
                "failed" to (e.message ?: e.javaClass.simpleName)
            }
            main.post { done(result.first, result.second) }
        }.start()
    }

    private fun download(context: Context, url: String, sha256: String): File {
        val dir = File(context.cacheDir, "update").apply { mkdirs() }
        dir.listFiles()?.forEach { it.delete() }
        val out = File(dir, "getsms-gateway.apk")
        var target = URL(url)
        var conn: HttpURLConnection
        var hops = 0
        while (true) {  // follow redirects by hand: HttpURLConnection does not cross http -> https
            conn = (target.openConnection() as HttpURLConnection).apply {
                connectTimeout = 20_000
                readTimeout = 60_000
                instanceFollowRedirects = false
            }
            val code = conn.responseCode
            if (code in 300..399 && hops < 5) {
                target = URL(target, conn.getHeaderField("Location"))
                conn.disconnect()
                hops++
                continue
            }
            if (code != 200) throw IllegalStateException("download failed (HTTP $code)")
            break
        }
        val digest = MessageDigest.getInstance("SHA-256")
        var total = 0L
        conn.inputStream.use { input ->
            out.outputStream().use { output ->
                val buf = ByteArray(64 * 1024)
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    total += n
                    if (total > MAX_BYTES) throw IllegalStateException("download too large")
                    digest.update(buf, 0, n)
                    output.write(buf, 0, n)
                }
            }
        }
        conn.disconnect()
        val got = digest.digest().joinToString("") { "%02x".format(it) }
        if (got != sha256) {
            out.delete()
            throw IllegalStateException("the download does not match the server's checksum; not installed")
        }
        return out
    }

    /**
     * Why Android would refuse [apk] as an update of this app (another app, or signed with
     * another key), or null when it would install. Unknown (Android cannot read the file's
     * certificates): null, and Android's own check decides.
     */
    private fun signatureMismatch(context: Context, apk: File): String? {
        val info = context.packageManager.getPackageArchiveInfo(apk.path, sigFlags) ?: return null
        if (info.packageName != context.packageName) return "the download is another app (${info.packageName})"
        val theirs = certs(info)
        val ours = ownCerts(context)
        if (theirs.isEmpty() || ours.isEmpty() || theirs.any { it in ours }) return null
        return "signed with another key (${theirs.first().take(12)}… instead of ${ours.first().take(12)}…)"
    }

    @SuppressLint("RequestInstallPackagesPolicy")
    private fun commit(context: Context, apk: File) {
        val installer = context.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL).apply {
            setAppPackageName(context.packageName)
            setSize(apk.length())
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
            }
        }
        val id = installer.createSession(params)
        installer.openSession(id).use { session ->
            apk.inputStream().use { input ->
                session.openWrite("getsms-gateway.apk", 0, apk.length()).use { output ->
                    input.copyTo(output)
                    session.fsync(output)
                }
            }
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or
                (if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) PendingIntent.FLAG_MUTABLE else 0)
            val status = PendingIntent.getBroadcast(
                context,
                id,
                Intent(context, UpdateReceiver::class.java).setAction(UpdateReceiver.ACTION),
                flags,
            )
            session.commit(status.intentSender)
        }
    }

    /** Android needs a tap: open its screen, and leave a notification in case that is blocked. */
    @SuppressLint("MissingPermission") // a refused notification is caught
    fun askUser(context: Context, confirm: Intent) {
        confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        try {
            context.startActivity(confirm)
        } catch (_: Exception) {
            // Started from the background: Android may refuse; the notification below stays.
        }
        val nm = context.getSystemService(NotificationManager::class.java) ?: return
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL, "App updates", NotificationManager.IMPORTANCE_HIGH).apply {
                    description = "A new version of the gateway app is ready to install."
                },
            )
        }
        val pi = PendingIntent.getActivity(
            context,
            0,
            confirm,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val n = NotificationCompat.Builder(context, CHANNEL)
            .setSmallIcon(android.R.drawable.stat_sys_download_done)
            .setContentTitle("get.sms Gateway update ready")
            .setContentText("Tap to install it. The gateway carries on after the update.")
            .setContentIntent(pi)
            .setAutoCancel(true)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .build()
        try {
            NotificationManagerCompat.from(context).notify(NOTIFICATION_ID, n)
        } catch (_: SecurityException) {
        }
    }

    private const val CHANNEL = "app_updates"
    private const val NOTIFICATION_ID = 1301
}

/** PackageInstaller's answers for an update session. */
class UpdateReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != ACTION) return
        when (intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                @Suppress("DEPRECATION")
                val confirm = if (Build.VERSION.SDK_INT >= 33) {
                    intent.getParcelableExtra(Intent.EXTRA_INTENT, Intent::class.java)
                } else {
                    intent.getParcelableExtra(Intent.EXTRA_INTENT)
                }
                if (confirm != null) AppUpdater.askUser(context, confirm)
            }
            PackageInstaller.STATUS_SUCCESS -> Unit  // the app is being replaced and restarts by itself
            else -> {
                val msg = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE) ?: "the update was not installed"
                GatewayRuntime.updateResult(mapOf("status" to "failed", "error" to msg))
            }
        }
    }

    companion object {
        const val ACTION = "my.getgroup.getsms_gateway.UPDATE_STATUS"
    }
}
