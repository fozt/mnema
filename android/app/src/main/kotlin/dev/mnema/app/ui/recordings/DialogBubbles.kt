package dev.mnema.app.ui.recordings

import dev.mnema.app.i18n.tr
import dev.mnema.app.model.DialogLine

private const val MIC = "mic"
private val NUMBERED = Regex("^(mic|system) ([1-8])$")

/** Only the mic track without a number is me: of several speakers on the mic it is unknown which one. */
fun isMine(line: DialogLine): Boolean = line.speaker == MIC

/** The first line of a run by one speaker: it gets an avatar shape. */
fun firstInRun(dialog: List<DialogLine>, index: Int): Boolean = index == 0 || dialog[index - 1].speaker != dialog[index].speaker

/** Caption of a line: a numbered speaker by their track, a name as is; a whole track has none. */
fun speakerCaption(speaker: String): String? {
    val numbered = NUMBERED.matchEntire(speaker)
    return when {
        numbered == null -> speaker.takeUnless { it.isEmpty() || it == MIC || it == "system" }
        numbered.groupValues[1] == MIC -> tr("Speaker {n}", "n" to numbered.groupValues[2])
        else -> tr("Other {n}", "n" to numbered.groupValues[2])
    }
}
