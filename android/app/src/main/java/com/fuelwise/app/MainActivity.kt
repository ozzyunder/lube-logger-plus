package com.fuelwise.app

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothManager
import android.bluetooth.le.ScanCallback
import android.bluetooth.le.ScanResult
import android.companion.AssociationInfo
import android.companion.AssociationRequest
import android.companion.BluetoothDeviceFilter
import android.companion.CompanionDeviceManager
import android.content.Intent
import android.content.IntentSender
import android.content.pm.PackageManager
import android.graphics.Typeface
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.provider.Settings
import android.text.InputType
import android.view.View
import android.view.ViewGroup
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import org.json.JSONObject
import java.util.concurrent.Executors

/** Settings and status, built in code (no layout files, no extra libraries). */
class MainActivity : Activity() {
    private lateinit var prefs: Prefs
    private lateinit var root: LinearLayout
    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()
    private var statusView: TextView? = null
    private val bleFound = linkedMapOf<String, String>()
    private var showOthers = false
    private val tick = object : Runnable { override fun run() { showStatus(); main.postDelayed(this, 2000) } }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)
        Notes.channels(this)
        requestWindowFeature(android.view.Window.FEATURE_NO_TITLE)
        root = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(dp(16), dp(16), dp(16), dp(32)) }
        settings = ScrollView(this).apply { addView(root) }
        tabs = listOf(WebTab(this, "Fuelwise") { prefs.server.ifBlank { null } },
                      WebTab(this, "Navigator") { prefs.server.ifBlank { null } },
                      WebTab(this, "LubeLogger") { prefs.lubelogger.ifBlank { null } })
        val content = android.widget.FrameLayout(this)
        tabs.forEach { content.addView(it.view) }
        content.addView(settings)
        bar = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; setBackgroundColor(0xFF202124.toInt()) }
        listOf("⛽" to "Plan", "🧭" to "Navigate", "🔧" to "LubeLogger", "📍" to "Logger").forEachIndexed { i, (icon, label) ->
            bar.addView(TextView(this).apply {
                text = "$icon\n$label"; gravity = android.view.Gravity.CENTER; textSize = 12f
                setPadding(0, dp(6), 0, dp(6)); setTextColor(0xFFE8EAED.toInt())
                setOnClickListener { select(i) }
                setOnLongClickListener { if (i < 3) { tabs[i].reload(); toast("Reloading") }; true }
            }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        }
        val shell = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            addView(content, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f))
            addView(bar, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT))
            // Android 15 draws apps edge to edge: keep clear of the status bar and gesture bar
            setOnApplyWindowInsetsListener { v, ins ->
                if (Build.VERSION.SDK_INT >= 30) {
                    val b = ins.getInsets(android.view.WindowInsets.Type.systemBars() or android.view.WindowInsets.Type.ime())
                    v.setPadding(b.left, b.top, b.right, b.bottom)
                } else @Suppress("DEPRECATION") v.setPadding(ins.systemWindowInsetLeft, ins.systemWindowInsetTop,
                    ins.systemWindowInsetRight, ins.systemWindowInsetBottom)
                ins
            }
        }
        setContentView(shell)
        select(if (prefs.server.isBlank() || prefs.vehicles.isEmpty()) 3 else prefs.tab)
        handleIntent(intent)
    }

    private lateinit var settings: ScrollView
    private lateinit var tabs: List<WebTab>
    private lateinit var bar: LinearLayout
    private var current = 3

    private fun select(i: Int) {
        if (i < 3 && (if (i == 2) prefs.lubelogger else prefs.server).isBlank()) {
            toast(if (i == 2) "Set LubeLogger's address in Logger → Fuelwise server" else "Connect to your Fuelwise server first")
            if (current != 3) return
            return select(3)
        }
        current = i; prefs.tab = i
        tabs.forEachIndexed { k, t -> t.view.visibility = if (k == i) View.VISIBLE else View.GONE }
        settings.visibility = if (i == 3) View.VISIBLE else View.GONE
        when (i) { 0 -> tabs[0].show("/"); 1 -> tabs[1].show("/nav"); 2 -> tabs[2].show("/") }
        for (k in 0 until bar.childCount) (bar.getChildAt(k) as TextView).apply {
            setTextColor(if (k == i) 0xFF8AB4F8.toInt() else 0xFFE8EAED.toInt())
            setTypeface(null, if (k == i) Typeface.BOLD else Typeface.NORMAL)
        }
        if (i == 3) build()
    }

    @Deprecated("predictive back not used")
    override fun onBackPressed() {
        if (current < 3 && tabs[current].view.canGoBack()) tabs[current].view.goBack()
        else if (current != 0 && prefs.server.isNotBlank()) select(0)
        else @Suppress("DEPRECATION") super.onBackPressed()
    }

    @Deprecated("startActivityForResult API")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        @Suppress("DEPRECATION") super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == WebTab.FILE_REQ) tabs.forEach { it.onFileResult(resultCode, data) }
    }

    override fun onDestroy() { tabs.forEach { it.destroy() }; super.onDestroy() }

    override fun onNewIntent(intent: Intent) { super.onNewIntent(intent); handleIntent(intent) }

    override fun onResume() { super.onResume(); if (current == 3) build(); main.post(tick) }
    override fun onPause() { super.onPause(); main.removeCallbacks(tick) }

    private fun handleIntent(i: Intent?) {
        when (i?.action) {     // a background start that Android blocked: start it now from the foreground
            TripService.START -> TripService.send(this, TripService.START) { putExtras(i) }
            TripService.WATCH -> TripService.send(this, TripService.WATCH)
        }
        i?.getStringExtra("new_car")?.let { addr -> main.post { chooseVehicleFor(addr) } }
    }

    // ---------------------------------------------------------------- UI
    private fun build() {
        root.removeAllViews()
        title("Trip logger")
        text("Logs every drive in the background: starts when your phone connects to a car's Bluetooth, " +
            "reads the OBD2 adapter if the car has one, otherwise logs GPS and Fuelwise estimates the fuel.")

        section("Status")
        statusView = text("")
        row(button("Start trip now") { manualStart() }, button("End trip") { TripService.send(this, TripService.STOP) },
            button("Upload now") { io.execute { val ok = Queue.flush(this); main.post { toast(if (ok) "Uploaded" else prefs.lastStatus) } } })

        section("1. Fuelwise server")
        val url = edit(prefs.server, "https://fuelwise.example.com", InputType.TYPE_TEXT_VARIATION_URI)
        val key = edit(prefs.key, "Device key (only if the server sets one)", InputType.TYPE_TEXT_VARIATION_PASSWORD)
        val llUrl = edit(prefs.lubelogger, "LubeLogger address (filled in by Connect)", InputType.TYPE_TEXT_VARIATION_URI)
        val vs = prefs.vehicles
        val sv = text(if (vs.isEmpty()) "Not connected yet." else "Vehicles: " + vs.joinToString { it.name })
        button("Connect") {
            prefs.server = url.text.toString(); prefs.key = key.text.toString(); prefs.lubelogger = llUrl.text.toString()
            sv.text = "Connecting…"
            io.execute {
                val (code, body) = Queue.get(prefs, "/api/app/config")
                main.post {
                    if (code == 200) {
                        val cfg = JSONObject(body)
                        if (prefs.lubelogger.isBlank() && cfg.optString("lubelogger_url").isNotBlank()) prefs.lubelogger = cfg.optString("lubelogger_url")
                        val a = cfg.getJSONArray("vehicles")
                        val old = prefs.vehicles.associateBy { it.id }
                        prefs.vehicles = (0 until a.length()).map { a.getJSONObject(it) }.map { o ->
                            val id = o.getInt("id"); val prev = old[id]
                            Vehicle(id, o.optString("name"), o.optBoolean("diesel"),
                                if (o.isNull("tank_litres")) null else o.optDouble("tank_litres"),
                                prev?.fuelCommand ?: "", prev?.fuelFormula ?: "", prev?.fuelUnit ?: "%")
                        }
                        build(); toast("Connected: ${prefs.vehicles.size} vehicles")
                    } else sv.text = "Couldn't connect (${if (code < 0) body else "HTTP $code"}). Check the address; " +
                        "away from home the phone must reach Fuelwise (VPN or reverse proxy)."
                }
            }
        }

        section("2. Permissions")
        text(permSummary())
        row(button("Grant") { askPermissions() }, button("Battery: unrestricted") { askBattery() })
        text("Samsung: also Settings → Battery → Background usage limits → Never sleeping apps → add Fuelwise.", small = true)

        section("3. Your cars (Bluetooth head units)")
        if (vs.isEmpty()) text("Connect to the server first.")
        else {
            val bonded = bondedDevices()
            if (bonded.isEmpty()) text("No paired Bluetooth devices (or Bluetooth permission missing).")
            // linked cars first, then things that say they're car audio; phones, mice, earbuds... behind a button
            val linked = bonded.filter { prefs.device(it.address, "car") != null }
            val cars = bonded.filter { it !in linked && TripService.isCarClass(it) }
            val others = bonded.filter { it !in linked && it !in cars }
            (linked + cars).forEach { carRow(it, vs) }
            if (linked.isEmpty() && cars.isEmpty()) text("No car head units found among your paired devices. Pair the car in Android Bluetooth settings, or pick it below.", small = true)
            if (others.isNotEmpty()) {
                val box = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; visibility = if (showOthers) View.VISIBLE else View.GONE }
                button(if (showOthers) "Hide other devices" else "Show other paired devices (${others.size})") {
                    showOthers = !showOthers; build()
                }
                root.addView(box)
                if (showOthers) others.forEach { carRow(it, vs, box) }
            }
        }

        section("4. OBD2 adapters (optional)")
        text("Classic Bluetooth adapters must be paired in Android settings first. Bluetooth LE ones (e.g. Veepeak " +
            "OBDCheck BLE) aren't paired: press Scan with the adapter plugged in and the ignition on.", small = true)
        button("Scan for BLE adapters") { scanBle() }
        for (v in vs) obdRow(v)

        section("5. Options")
        val watch = CheckBox(this).apply {
            text = "Keep watching for the car (small permanent notification; most reliable)"; isChecked = prefs.watch
            setOnCheckedChangeListener { _, on -> prefs.watch = on; if (on) TripService.send(this@MainActivity, TripService.WATCH) else if (TripService.state == "watching") TripService.send(this@MainActivity, TripService.STOP) }
        }
        root.addView(watch)
        val grace = edit((prefs.endGraceSec / 60).toString(), "Minutes after the car disconnects", InputType.TYPE_CLASS_NUMBER)
        button("Save options") { prefs.endGraceSec = (grace.text.toString().toIntOrNull() ?: 3).coerceIn(0, 30) * 60; toast("Saved") }
        text("Device id: ${prefs.deviceId}", small = true)
        if (prefs.watch && prefs.devices.any { it.role == "car" } && TripService.state == "off") TripService.send(this, TripService.WATCH)
        showStatus()
    }

    private fun showStatus() {
        val s = when (TripService.state) {
            "trip" -> "● Logging a trip. ${TripService.info}"
            "watching" -> "Waiting for a car to connect."
            else -> if (prefs.devices.none { it.role == "car" }) "Set up a car below." else "Not running."
        }
        statusView?.text = s + "\nWaiting to upload: ${Queue.pending(this)} trip(s). ${prefs.lastStatus}"
    }

    @SuppressLint("MissingPermission")
    private fun bondedDevices(): List<BluetoothDevice> = try {
        (getSystemService(BLUETOOTH_SERVICE) as BluetoothManager).adapter?.bondedDevices?.sortedBy { it.name ?: "" } ?: emptyList()
    } catch (e: SecurityException) { emptyList() }

    @SuppressLint("MissingPermission")
    private fun carRow(d: BluetoothDevice, vs: List<Vehicle>, parent: LinearLayout = root) {
        val name = nameOf(d)
        val cur = prefs.device(d.address, "car")
        val card = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(12), dp(10), dp(12), dp(10))
            background = android.graphics.drawable.GradientDrawable().apply {
                cornerRadius = dp(12).toFloat()
                setColor(if (cur != null) 0x3326A269 else 0x1A888888)
            }
            layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
                .apply { topMargin = dp(8) }
        }
        card.addView(TextView(this).apply { text = name; textSize = 16f; setTypeface(null, Typeface.BOLD) })
        card.addView(TextView(this).apply {
            textSize = 12f; alpha = 0.7f
            text = when {
                cur != null -> "Starts a trip in ${vs.firstOrNull { it.id == cur.vehicleId }?.name ?: "vehicle ${cur.vehicleId}"}"
                TripService.isCarClass(d) -> "Car audio · not linked yet"
                else -> d.address
            }
        })
        val labels = listOf("Not a car") + vs.map { it.name }
        card.addView(spinner(labels, vs.indexOfFirst { it.id == cur?.vehicleId } + 1) { pos ->
            prefs.setDevice(if (pos == 0) null else Device(d.address, name, "car", vs[pos - 1].id), d.address, "car")
            if (pos > 0) TripService.send(this, TripService.WATCH)
            build()
        }.apply { layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT) })
        if (cur != null) card.addView(Button(this).apply {
            text = "Allow background start"; textSize = 13f; isAllCaps = false
            setOnClickListener { associate(d.address) }
        })
        parent.addView(card)
    }

    private fun obdRow(v: Vehicle) {
        root.addView(TextView(this).apply { text = v.name; setTypeface(null, Typeface.BOLD); setPadding(0, dp(10), 0, 0) })
        val cur = prefs.obdFor(v.id)
        val bonded = bondedDevices()
        val opts = mutableListOf<Device?>(null)
        bonded.forEach { d -> opts += Device(d.address, nameOf(d), "obd", v.id, ble = false) }
        bleFound.forEach { (a, n) -> if (opts.none { it?.address == a }) opts += Device(a, n, "obd", v.id, ble = true) }
        if (cur != null && opts.none { it?.address == cur.address }) opts += cur
        val labels = opts.map { if (it == null) "No adapter (GPS only)" else it.name + if (it.ble) " (BLE)" else "" }
        root.addView(spinner(labels, opts.indexOfFirst { it?.address == cur?.address }.coerceAtLeast(0)) { pos ->
            val old = prefs.obdFor(v.id)
            if (old != null) prefs.setDevice(null, old.address, "obd")
            opts[pos]?.let { prefs.setDevice(it, it.address, "obd") }
        })
        val adv = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; visibility = View.GONE }
        root.addView(Button(this).apply {
            text = "Custom fuel-level PID…"; textSize = 12f; isAllCaps = false
            setOnClickListener { adv.visibility = if (adv.visibility == View.GONE) View.VISIBLE else View.GONE }
        })
        root.addView(adv)
        adv.addView(TextView(this).apply {
            textSize = 12f
            text = "For cars that don't answer the standard fuel PID (2F), e.g. older Toyota diesels: the request " +
                "(setup commands first, separated by ;) and a formula over the reply bytes A, B, C… Check it against the " +
                "dash gauge before trusting it."
        })
        val cmd = EditText(this).apply { hint = "e.g. ATSH7C0;2129"; setText(v.fuelCommand); isSingleLine = true }
        val f = EditText(this).apply { hint = "e.g. A*0.5"; setText(v.fuelFormula); isSingleLine = true }
        val unit = spinner(listOf("%", "L"), if (v.fuelUnit == "L") 1 else 0) {}
        adv.addView(cmd); adv.addView(f); adv.addView(unit)
        adv.addView(Button(this).apply {
            text = "Save"; setOnClickListener {
                prefs.vehicles = prefs.vehicles.map {
                    if (it.id == v.id) it.copy(fuelCommand = cmd.text.toString().trim(), fuelFormula = f.text.toString().trim(),
                        fuelUnit = unit.selectedItem.toString()) else it
                }
                toast("Saved")
            }
        })
    }

    @SuppressLint("MissingPermission")
    private fun nameOf(d: BluetoothDevice) = try { d.name ?: d.address } catch (e: SecurityException) { d.address }

    private fun chooseVehicleFor(address: String) {
        val vs = prefs.vehicles
        if (vs.isEmpty()) { toast("Connect to the server first"); return }
        val dev = bondedDevices().firstOrNull { it.address == address }
        val name = dev?.let { nameOf(it) } ?: address
        AlertDialog.Builder(this).setTitle("Which vehicle is \"$name\"?")
            .setItems((vs.map { it.name } + "Not a car").toTypedArray()) { _, which ->
                if (which < vs.size) {
                    prefs.setDevice(Device(address, name, "car", vs[which].id), address, "car")
                    TripService.send(this, TripService.START) { putExtra("vehicle", vs[which].id); putExtra("car", name); putExtra("address", address) }
                } else prefs.setDevice(Device(address, name, "ignore", -1), address, "ignore")
                build()
            }.show()
    }

    private fun manualStart() {
        val vs = prefs.vehicles
        if (vs.isEmpty()) { toast("Connect to the server first"); return }
        AlertDialog.Builder(this).setTitle("Start a trip in…").setItems(vs.map { it.name }.toTypedArray()) { _, w ->
            TripService.send(this, TripService.START) { putExtra("vehicle", vs[w].id); putExtra("car", "manual") }
        }.show()
    }

    // ---------------------------------------------------------------- permissions
    private fun granted(p: String) = checkSelfPermission(p) == PackageManager.PERMISSION_GRANTED

    private fun permSummary(): String {
        val items = mutableListOf<String>()
        items += (if (granted(Manifest.permission.ACCESS_FINE_LOCATION)) "✓" else "✗") + " precise location"
        if (Build.VERSION.SDK_INT >= 29) items += (if (granted(Manifest.permission.ACCESS_BACKGROUND_LOCATION)) "✓" else "✗") + " location all the time"
        if (Build.VERSION.SDK_INT >= 31) items += (if (granted(Manifest.permission.BLUETOOTH_CONNECT)) "✓" else "✗") + " nearby devices"
        if (Build.VERSION.SDK_INT >= 33) items += (if (granted(Manifest.permission.POST_NOTIFICATIONS)) "✓" else "✗") + " notifications"
        val pm = getSystemService(PowerManager::class.java)
        items += (if (pm.isIgnoringBatteryOptimizations(packageName)) "✓" else "✗") + " battery unrestricted"
        return items.joinToString("   ")
    }

    private fun askPermissions() {
        val first = mutableListOf(Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION)
        if (Build.VERSION.SDK_INT >= 31) first += listOf(Manifest.permission.BLUETOOTH_CONNECT, Manifest.permission.BLUETOOTH_SCAN)
        if (Build.VERSION.SDK_INT >= 33) first += Manifest.permission.POST_NOTIFICATIONS
        val missing = first.filterNot { granted(it) }
        when {
            missing.isNotEmpty() -> requestPermissions(missing.toTypedArray(), 1)
            Build.VERSION.SDK_INT >= 29 && !granted(Manifest.permission.ACCESS_BACKGROUND_LOCATION) -> {
                AlertDialog.Builder(this).setTitle("Location all the time")
                    .setMessage("Trips start while the phone is in your pocket, so Fuelwise needs location \"Allow all the time\". " +
                        "Android only uses it while a trip is being logged (you'll see the notification).")
                    .setPositiveButton("Continue") { _, _ -> requestPermissions(arrayOf(Manifest.permission.ACCESS_BACKGROUND_LOCATION), 2) }
                    .setNegativeButton("Not now", null).show()
            }
            else -> toast("All permissions granted")
        }
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        build()
        if (requestCode == 1 && grantResults.all { it == PackageManager.PERMISSION_GRANTED }) askPermissions()
    }

    @SuppressLint("BatteryLife")
    private fun askBattery() {
        val pm = getSystemService(PowerManager::class.java)
        if (pm.isIgnoringBatteryOptimizations(packageName)) { toast("Already unrestricted"); return }
        startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName")))
    }

    /** Pairing the head unit as a "companion device" lets Android start trips from the background. */
    private fun associate(address: String) {
        val cdm = getSystemService(CompanionDeviceManager::class.java) ?: return toast("Not supported on this phone")
        val req = AssociationRequest.Builder()
            .addDeviceFilter(BluetoothDeviceFilter.Builder().setAddress(address).build()).setSingleDevice(true).build()
        val cb = object : CompanionDeviceManager.Callback() {
            @Deprecated("API < 33")
            override fun onDeviceFound(sender: IntentSender) { launch(sender) }
            override fun onAssociationPending(sender: IntentSender) { launch(sender) }
            override fun onAssociationCreated(info: AssociationInfo) { main.post { toast("Background start allowed") } }
            override fun onFailure(error: CharSequence?) { main.post { toast("Couldn't pair: $error") } }
            fun launch(s: IntentSender) = try { startIntentSenderForResult(s, 5, null, 0, 0, 0) } catch (e: Exception) { toast(e.message ?: "error") }
        }
        @Suppress("DEPRECATION") cdm.associate(req, cb, main)
    }

    @SuppressLint("MissingPermission")
    private fun scanBle() {
        if (Build.VERSION.SDK_INT >= 31 && !granted(Manifest.permission.BLUETOOTH_SCAN)) { askPermissions(); return }
        val sc = (getSystemService(BLUETOOTH_SERVICE) as BluetoothManager).adapter?.bluetoothLeScanner ?: return toast("Bluetooth is off")
        val cb = object : ScanCallback() {
            override fun onScanResult(type: Int, r: ScanResult) {
                val n = r.scanRecord?.deviceName ?: (try { r.device.name } catch (e: SecurityException) { null }) ?: return
                if (Regex("(?i)obd|elm|vlink|veepeak|vgate|icar|v-?link|konnwei|carista").containsMatchIn(n)) bleFound[r.device.address] = n
            }
        }
        toast("Scanning for 10 s…")
        sc.startScan(cb)
        main.postDelayed({
            try { sc.stopScan(cb) } catch (_: Exception) {}
            toast(if (bleFound.isEmpty()) "No BLE OBD adapters found" else "Found: ${bleFound.values.joinToString()}")
            build()
        }, 10_000)
    }

    // ---------------------------------------------------------------- small view helpers
    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()
    private fun toast(s: String) = Toast.makeText(this, s, Toast.LENGTH_LONG).show()
    private fun title(s: String) = root.addView(TextView(this).apply { text = s; textSize = 26f; setTypeface(null, Typeface.BOLD) })
    private fun section(s: String) = root.addView(TextView(this).apply {
        text = s; textSize = 18f; setTypeface(null, Typeface.BOLD); setPadding(0, dp(20), 0, dp(4))
    })
    private fun text(s: String, small: Boolean = false) = TextView(this).apply {
        text = s; textSize = if (small) 12f else 14f; setPadding(0, dp(2), 0, dp(2))
    }.also { root.addView(it) }
    private fun edit(v: String, hint: String, type: Int) = EditText(this).apply {
        setText(v); this.hint = hint; isSingleLine = true; inputType = InputType.TYPE_CLASS_TEXT or type
    }.also { root.addView(it) }
    private fun button(s: String, f: () -> Unit) = Button(this).apply { text = s; isAllCaps = false; setOnClickListener { f() } }
        .also { root.addView(it) }
    private fun row(vararg views: View) = root.addView(LinearLayout(this).apply {
        orientation = LinearLayout.HORIZONTAL
        views.forEach { v -> (v.parent as? ViewGroup)?.removeView(v); addView(v, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)) }
    })
    private fun spinner(items: List<String>, sel: Int, onPick: (Int) -> Unit) = Spinner(this).apply {
        adapter = ArrayAdapter(this@MainActivity, android.R.layout.simple_spinner_dropdown_item, items)
        setSelection(sel.coerceIn(0, maxOf(0, items.size - 1)), false)
        onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            var first = true
            override fun onItemSelected(p: AdapterView<*>?, v: View?, pos: Int, id: Long) { if (first) { first = false; return }; onPick(pos) }
            override fun onNothingSelected(p: AdapterView<*>?) {}
        }
    }
}
