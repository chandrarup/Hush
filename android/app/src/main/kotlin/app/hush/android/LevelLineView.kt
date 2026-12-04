package app.hush.android

import android.content.Context
import android.graphics.BlurMaskFilter
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.Path
import android.view.View
import kotlin.math.PI
import kotlin.math.sin

/** A glowing line that follows the voice: flat when quiet, a moving wave when speaking. */
class LevelLineView(context: Context) : View(context) {
    private val density = resources.displayMetrics.density
    private val glow = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE; strokeCap = Paint.Cap.ROUND; strokeWidth = 6 * density
        color = 0x99B69CFF.toInt(); maskFilter = BlurMaskFilter(9 * density, BlurMaskFilter.Blur.NORMAL)
    }
    private val line = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE; strokeCap = Paint.Cap.ROUND; strokeWidth = 2.2f * density; color = 0xFFD9CCFF.toInt()
    }
    private val path = Path()
    private var target = 0f
    private var shown = 0f
    private var phase = 0f
    var active = false
        set(value) { field = value; if (!value) target = 0f; invalidate() }

    init { setLayerType(LAYER_TYPE_SOFTWARE, null) }

    fun setLevel(value: Float) { target = value.coerceIn(0f, 1f); if (active) postInvalidateOnAnimation() }

    override fun onDraw(canvas: Canvas) {
        // Rise fast, fall slowly, like a level meter.
        shown += (target - shown) * (if (target > shown) 0.45f else 0.12f)
        phase += 0.22f
        val w = width.toFloat(); val mid = height / 2f
        val amplitude = (height / 2f - 10 * density) * shown
        path.reset()
        val steps = 48
        for (i in 0..steps) {
            val t = i / steps.toFloat()
            val envelope = sin(PI * t).toFloat()
            val y = mid + amplitude * envelope * (0.65f * sin(t * 11f + phase) + 0.35f * sin(t * 23f - phase * 1.7f))
            val x = 12 * density + t * (w - 24 * density)
            if (i == 0) path.moveTo(x, y) else path.lineTo(x, y)
        }
        glow.alpha = if (active) 0x99 else 0x33
        line.alpha = if (active) 0xFF else 0x66
        canvas.drawPath(path, glow)
        canvas.drawPath(path, line)
        if (active || shown > 0.01f) postInvalidateOnAnimation()
    }
}
