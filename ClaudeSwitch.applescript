-- Claude Switch: one click to move the Claude app to another account with every session.
-- Build: osacompile -o "$HOME/Applications/Claude Switch.app" ClaudeSwitch.applescript
on run
	set tool to (POSIX path of (path to home folder)) & ".local/bin/claude-switch"
	try
		set raw to do shell script quoted form of tool & " menu"
	on error errMsg
		display alert "Claude Switch" message errMsg as warning
		return
	end try
	set theLines to paragraphs of raw
	set defaultKey to item 1 of theLines
	set keys to {}
	set labels to {}
	set defaultLabel to missing value
	set AppleScript's text item delimiters to tab
	repeat with i from 2 to count of theLines
		set parts to text items of (item i of theLines)
		if (count of parts) ≥ 2 then
			set end of keys to item 1 of parts
			set end of labels to item 2 of parts
			if item 1 of parts is defaultKey then set defaultLabel to item 2 of parts
		end if
	end repeat
	set AppleScript's text item delimiters to ""
	if defaultLabel is missing value then set defaultLabel to item 1 of labels
	set choice to choose from list labels with title "Claude Switch" with prompt "Claude quits, switches account and plan, brings every session into the sidebar, and reopens." default items {defaultLabel} OK button name "Switch" cancel button name "Cancel"
	if choice is false then return
	set picked to item 1 of choice
	set k to "sync"
	repeat with i from 1 to count of labels
		if item i of labels is picked then set k to item i of keys
	end repeat
	do shell script quoted form of tool & " " & quoted form of k & " --gui > /dev/null 2>&1 &"
end run
