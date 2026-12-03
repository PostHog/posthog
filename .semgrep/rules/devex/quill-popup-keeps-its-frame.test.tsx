// @ts-nocheck

// ruleid: quill-popup-keeps-its-frame
const NoFrame = <PopoverContent className="w-auto overflow-hidden border-none p-0 shadow-none ring-0">x</PopoverContent>

// ruleid: quill-popup-keeps-its-frame
const NoRing = <DropdownMenuContent align="start" className={cn('min-w-64', 'ring-0')}>x</DropdownMenuContent>

// ruleid: quill-popup-keeps-its-frame
const SelfClosing = <ComboboxContent className="shadow-none" />

// ok: quill-popup-keeps-its-frame
const Padding = <PopoverContent className="w-auto overflow-hidden p-0">x</PopoverContent>

// ok: quill-popup-keeps-its-frame
const OtherElement = <div className="ring-0 shadow-none">x</div>

// ok: quill-popup-keeps-its-frame
const Hover = <PopoverContent className="hover:shadow-md ring-1">x</PopoverContent>
