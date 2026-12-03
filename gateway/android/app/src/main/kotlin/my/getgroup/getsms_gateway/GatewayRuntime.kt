package my.getgroup.getsms_gateway

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.PowerManager
import android.provider.Settings
import androidx.core.content.ContextCompat
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.embedding.engine.FlutterEngineCache
import io.flutter.embedding.engine.dart.DartExecutor
import io.flutter.plugin.common.EventChannel
import io.flutter.plugin.common.MethodChannel

/**
 * The gateway's one Flutter engine, owned by the process rather than the
 * screen: the service starts it when the app was not open (after a reboot,
 * an update, or Android killing the app), and the screen only attaches to
 * it, so closing or swiping the app away leaves the gateway loop running.
 *
 * The Dart side's view of the phone (lib/src/sms_platform.dart):
 * `getsms.gateway/sms` for sending, the received-SMS queue, SIMs, the
 * foreground service and battery settings; `getsms.gateway/sms_in` for
 * SMS as they arrive. Native calls Dart's `resume` when the service is
 * (re)started, so the gateway turns itself back on if it was left on.
 */
object GatewayRuntime {
    private const val ENGINE_ID = "gateway"
    private const val METHODS = "getsms.gateway/sms"
    private const val EVENTS = "getsms.gateway/sms_in"

    private var methods: MethodChannel? = null

    /** An install that failed after it was handed to Android: tell the Dart side, if running. */
    fun updateResult(result: Map<String, Any?>) {
        methods?.invokeMethod("updateResult", result)
    }

    /** The engine, started (running the app's main()) on first use. Main thread only. */
    fun engine(context: Context): FlutterEngine {
        FlutterEngineCache.getInstance().get(ENGINE_ID)?.let { return it }
        val app = context.applicationContext
        val engine = FlutterEngine(app)
        attach(engine, app)
        engine.dartExecutor.executeDartEntrypoint(DartExecutor.DartEntrypoint.createDefault())
        FlutterEngineCache.getInstance().put(ENGINE_ID, engine)
        return engine
    }

    /**
     * The service came up: a new engine turns the gateway on from main();
     * a running one is asked to, in case it stopped.
     */
    fun resume(context: Context) {
        if (FlutterEngineCache.getInstance().get(ENGINE_ID) == null) {
            engine(context)
        } else {
            methods?.invokeMethod("resume", null)
        }
    }

    private fun attach(engine: FlutterEngine, app: Context) {
        val messenger = engine.dartExecutor.binaryMessenger
        val sender = SmsSender(app)

        methods = MethodChannel(messenger, METHODS).apply {
            setMethodCallHandler { call, result ->
                when (call.method) {
                    "send" -> {
                        val to = call.argument<String>("to")
                        val body = call.argument<String>("body")
                        val subscriptionId = call.argument<Int>("subscriptionId")
                        when {
                            to.isNullOrBlank() || body.isNullOrEmpty() ->
                                result.success(mapOf("ok" to false, "error" to "No number or text."))
                            ContextCompat.checkSelfPermission(app, Manifest.permission.SEND_SMS)
                                != PackageManager.PERMISSION_GRANTED ->
                                result.success(mapOf("ok" to false, "error" to "The SMS permission is off."))
                            else -> sender.send(to, body, subscriptionId) { ok, error ->
                                result.success(mapOf("ok" to ok, "error" to error))
                            }
                        }
                    }
                    "pending" -> result.success(InboxStore.pending(app))
                    "acknowledge" -> {
                        InboxStore.acknowledge(app, call.argument<List<String>>("ids") ?: emptyList())
                        result.success(null)
                    }
                    "sims" -> result.success(Sims.list(app))
                    "startService" -> try {
                        GatewayService.start(app, call.argument<String>("text") ?: "Online")
                        result.success(null)
                    } catch (e: Exception) {
                        result.error("service", e.message, null)
                    }
                    "stopService" -> {
                        GatewayService.stop(app)
                        result.success(null)
                    }
                    "phoneStatus" -> result.success(
                        try {
                            PhoneStatus.read(app)
                        } catch (_: Exception) {
                            emptyMap<String, Any?>()
                        },
                    )
                    "appBuild" -> result.success(AppUpdater.versionCode(app))
                    "appCert" -> result.success(
                        try {
                            AppUpdater.ownCerts(app).firstOrNull()
                        } catch (_: Exception) {
                            null
                        },
                    )
                    "canInstallUpdates" -> result.success(AppUpdater.canInstall(app))
                    "openInstallSettings" -> {
                        try {
                            AppUpdater.openInstallSettings(app)
                        } catch (_: Exception) {
                        }
                        result.success(null)
                    }
                    "installUpdate" -> {
                        val url = call.argument<String>("url")
                        val sha = call.argument<String>("sha256")
                        if (url.isNullOrBlank() || sha.isNullOrBlank()) {
                            result.success(mapOf("status" to "failed", "error" to "No address or checksum."))
                        } else {
                            AppUpdater.install(app, url, sha) { status, error ->
                                result.success(mapOf("status" to status, "error" to error))
                            }
                        }
                    }
                    "batteryOptimized" -> {
                        val pm = app.getSystemService(PowerManager::class.java)
                        result.success(pm != null && !pm.isIgnoringBatteryOptimizations(app.packageName))
                    }
                    "requestBatteryExemption" -> {
                        try {
                            app.startActivity(
                                Intent(
                                    Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                                    Uri.parse("package:${app.packageName}"),
                                ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
                            )
                        } catch (e: Exception) {
                            app.startActivity(
                                Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS)
                                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
                            )
                        }
                        result.success(null)
                    }
                    else -> result.notImplemented()
                }
            }
        }

        EventChannel(messenger, EVENTS).setStreamHandler(
            object : EventChannel.StreamHandler {
                override fun onListen(arguments: Any?, events: EventChannel.EventSink) {
                    InboxStore.listener = { events.success(it) }
                }

                override fun onCancel(arguments: Any?) {
                    InboxStore.listener = null
                }
            },
        )
    }
}
