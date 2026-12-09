using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Windows.Forms;

namespace NativeDesktop
{
    internal static class Theme
    {
        private static readonly bool Contrast = SystemInformation.HighContrast;
        public static readonly Color Ink = Contrast ? SystemColors.WindowText : Color.FromArgb(25, 36, 59);
        public static readonly Color Muted = Contrast ? Ink : Color.FromArgb(76, 92, 116);
        public static readonly Color Blue = Contrast ? SystemColors.Highlight : Color.FromArgb(22, 81, 183);
        public static readonly Color Green = Contrast ? Ink : Color.FromArgb(15, 108, 74);
        public static readonly Color Amber = Contrast ? Ink : Color.FromArgb(136, 75, 17);
        public static readonly Color Red = Contrast ? Ink : Color.FromArgb(156, 45, 55);
        public static readonly Color Surface = Contrast ? SystemColors.Window : Color.FromArgb(250, 252, 255);
        private static readonly Color Line = Contrast ? Ink : Color.FromArgb(218, 227, 241);

        public static Label Label(string text, int size, bool strong = false, bool quiet = false)
        {
            return new Label {
                AutoSize = false, Dock = DockStyle.Fill, Text = text, ForeColor = quiet ? Muted : Ink,
                BackColor = Color.Transparent, AutoEllipsis = true, UseMnemonic = false,
                Font = new Font("Microsoft YaHei UI", size, strong ? FontStyle.Bold : FontStyle.Regular)
            };
        }

        public static Button Button(string title, bool primary = false)
        {
            var button = new Button {
                Text = title, FlatStyle = FlatStyle.Flat, UseVisualStyleBackColor = false,
                BackColor = primary ? Blue : Surface, ForeColor = primary ? SystemColors.HighlightText : Ink,
                Cursor = Cursors.Hand, Padding = new Padding(5, 0, 5, 0), UseMnemonic = false
            };
            button.FlatAppearance.BorderColor = primary ? Blue : Line;
            button.FlatAppearance.MouseOverBackColor = primary || Contrast ? Blue : Color.FromArgb(233, 241, 255);
            if (primary)
            {
                button.EnabledChanged += delegate {
                    button.BackColor = button.Enabled ? Blue :
                        (Contrast ? SystemColors.Control : Color.FromArgb(223, 231, 244));
                    button.FlatAppearance.BorderColor = button.Enabled ? Blue : Line;
                };
            }
            return button;
        }

        public static void PaintBackground(Graphics graphics, Rectangle bounds)
        {
            if (Contrast) { graphics.Clear(SystemColors.Window); return; }
            using (var brush = new LinearGradientBrush(bounds, Color.FromArgb(246, 246, 255),
                Color.FromArgb(222, 235, 249), LinearGradientMode.ForwardDiagonal))
                graphics.FillRectangle(brush, bounds);
        }

        public static void History(ListView view)
        {
            view.BackColor = Surface;
            view.ForeColor = Ink;
            view.OwnerDraw = !Contrast;
            view.DrawColumnHeader += delegate(object sender, DrawListViewColumnHeaderEventArgs args) {
                using (var fill = new SolidBrush(Color.FromArgb(235, 241, 250)))
                    args.Graphics.FillRectangle(fill, args.Bounds);
                CellText(args.Graphics, args.Bounds, args.Header.Text, args.Font, Muted);
            };
            view.DrawSubItem += delegate(object sender, DrawListViewSubItemEventArgs args) {
                bool selected = args.Item.Selected;
                using (var fill = new SolidBrush(selected ? Color.FromArgb(220, 234, 255) :
                    (args.ItemIndex % 2 == 0 ? Surface : Color.FromArgb(241, 246, 253))))
                    args.Graphics.FillRectangle(fill, args.Bounds);
                CellText(args.Graphics, args.Bounds, args.SubItem.Text, args.Item.Font,
                    args.ColumnIndex == 2 ? args.SubItem.ForeColor : Ink);
                if (selected && args.Item.Focused && args.ColumnIndex == 0 && view.Focused)
                    ControlPaint.DrawFocusRectangle(args.Graphics, args.Bounds);
            };
        }

        private static void CellText(Graphics graphics, Rectangle bounds, string text, Font font, Color color)
        {
            bounds.Inflate(-9, 0);
            if (bounds.Width > 0)
                TextRenderer.DrawText(graphics, text, font, bounds, color,
                    TextFormatFlags.VerticalCenter | TextFormatFlags.SingleLine | TextFormatFlags.EndEllipsis | TextFormatFlags.NoPrefix);
        }

        internal sealed class SurfacePanel : Panel
        {
            public SurfacePanel()
            {
                DoubleBuffered = true;
                BackColor = Color.Transparent;
            }

            protected override void OnPaintBackground(PaintEventArgs args)
            {
                base.OnPaintBackground(args);
                if (Width < 30 || Height < 30) return;
                Graphics graphics = args.Graphics;
                var old = graphics.SmoothingMode;
                graphics.SmoothingMode = SmoothingMode.AntiAlias;
                const int diameter = 24;
                using (var outline = new GraphicsPath())
                {
                    outline.AddArc(1, 1, diameter, diameter, 180, 90);
                    outline.AddArc(Width - diameter - 2, 1, diameter, diameter, 270, 90);
                    outline.AddArc(Width - diameter - 2, Height - diameter - 2, diameter, diameter, 0, 90);
                    outline.AddArc(1, Height - diameter - 2, diameter, diameter, 90, 90);
                    outline.CloseFigure();
                    using (var fill = new SolidBrush(Contrast ? Surface : Color.FromArgb(202, Color.White)))
                        graphics.FillPath(fill, outline);
                    using (var border = new Pen(Line))
                        graphics.DrawPath(border, outline);
                }
                graphics.SmoothingMode = old;
            }
        }
    }
}
