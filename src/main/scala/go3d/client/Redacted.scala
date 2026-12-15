package go3d.client

/** How the clients log a player's bearer token: its first [[VisibleTokenChars]] characters, which
  * tell the tokens of a log apart, followed by "…", so that nobody who reads a log can move for the
  * player.
  */
object Redacted:
  val VisibleTokenChars = 4

  def token(token: String): String = s"${token.take(VisibleTokenChars)}…"
