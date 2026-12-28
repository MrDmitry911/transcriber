package ru.transcriber.app

import android.app.PendingIntent
import android.content.Intent
import android.os.Build
import android.service.quicksettings.Tile
import android.service.quicksettings.TileService
import androidx.lifecycle.Observer

/** Кнопка в шторке: нажал — запись пошла, нажал ещё раз — остановилась. */
class RecordTile : TileService() {
    private val watch = Observer<Rec.State> { show() }

    override fun onStartListening() { Rec.state.observeForever(watch) }
    override fun onStopListening() { Rec.state.removeObserver(watch) }

    private fun show() {
        val t = qsTile ?: return
        t.state = if (Rec.active) Tile.STATE_ACTIVE else Tile.STATE_INACTIVE
        t.label = if (Rec.active) "Остановить" else getString(R.string.quick_record)
        t.updateTile()
    }

    @Suppress("DEPRECATION", "StartActivityAndCollapseDeprecated")
    override fun onClick() {
        if (Rec.active) {
            RecorderService.send(this, RecorderService.STOP)
            return
        }
        val i = Intent(this, RecordActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        if (Build.VERSION.SDK_INT >= 34)
            startActivityAndCollapse(PendingIntent.getActivity(this, 5, i, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT))
        else startActivityAndCollapse(i)
    }
}
