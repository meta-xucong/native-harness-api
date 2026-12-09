$ErrorActionPreference = 'Stop'
Add-Type -ReferencedAssemblies 'System.Drawing' -TypeDefinition @'
using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;

public static class NativeIconArtwork
{
    private static Bitmap Draw(int size)
    {
        var image = new Bitmap(size, size, PixelFormat.Format32bppArgb);
        using (var canvas = Graphics.FromImage(image))
        using (var tile = new GraphicsPath())
        {
            canvas.SmoothingMode = SmoothingMode.AntiAlias;
            canvas.ScaleTransform(size / 100f, size / 100f);
            tile.AddArc(5, 5, 42, 42, 180, 90);
            tile.AddArc(53, 5, 42, 42, 270, 90);
            tile.AddArc(53, 53, 42, 42, 0, 90);
            tile.AddArc(5, 53, 42, 42, 90, 90);
            tile.CloseFigure();

            using (var fill = new LinearGradientBrush(new Point(8, 12), new Point(90, 93),
                Color.FromArgb(21, 42, 94), Color.FromArgb(14, 104, 153)))
            using (var mark = new Pen(Color.FromArgb(244, 251, 255), 11))
            using (var terminal = new SolidBrush(Color.FromArgb(137, 247, 234)))
            {
                canvas.FillPath(fill, tile);
                mark.StartCap = mark.EndCap = LineCap.Round;
                mark.LineJoin = LineJoin.Round;
                canvas.DrawLines(mark, new[] { new Point(31, 69), new Point(31, 32), new Point(69, 69), new Point(69, 31) });
                canvas.FillEllipse(terminal, 63.5f, 25.5f, 11, 11);
            }
        }
        return image;
    }

    public static void Write(string icoFile, string previewFile)
    {
        int[] sizes = { 16, 20, 24, 32, 40, 48, 64, 128, 256 };
        var frames = new byte[sizes.Length][];
        for (int i = 0; i < sizes.Length; i++)
        {
            using (var frame = Draw(sizes[i]))
            using (var png = new MemoryStream())
            {
                frame.Save(png, ImageFormat.Png);
                frames[i] = png.ToArray();
            }
        }

        using (var file = File.Create(icoFile))
        using (var output = new BinaryWriter(file))
        {
            output.Write((ushort)0);
            output.Write((ushort)1);
            output.Write((ushort)sizes.Length);
            int offset = 6 + sizes.Length * 16;
            for (int i = 0; i < sizes.Length; i++)
            {
                byte edge = (byte)(sizes[i] % 256);
                output.Write(edge);
                output.Write(edge);
                output.Write((ushort)0);
                output.Write((ushort)1);
                output.Write((ushort)32);
                output.Write(frames[i].Length);
                output.Write(offset);
                offset += frames[i].Length;
            }
            foreach (var frame in frames) output.Write(frame);
        }
        File.WriteAllBytes(previewFile, frames[frames.Length - 1]);
    }
}
'@

[NativeIconArtwork]::Write((Join-Path $PSScriptRoot 'NativeHarness.ico'), (Join-Path $PSScriptRoot 'NativeHarness-logo.png'))
