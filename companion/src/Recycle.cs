// Loaded only by the Windows companion. Ask the Shell to recycle one item,
// then veto the operation if the Shell plans an ordinary delete instead.
using System;
using System.Runtime.InteropServices;

[ComImport, Guid("947AAB5F-0A5C-4C13-B4D6-4BF7836FC9F8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IFileOperation {
    // Unused COM slots must retain their vtable positions.
    void Advise(); void Unadvise();
    void SetOperationFlags(uint flags);
    void SetProgressMessage(); void SetProgressDialog(); void SetProperties(); void SetOwnerWindow();
    void ApplyPropertiesToItem(); void ApplyPropertiesToItems(); void RenameItem(); void RenameItems();
    void MoveItem(); void MoveItems(); void CopyItem(); void CopyItems();
    void DeleteItem(IntPtr item, IFileOperationProgressSink sink);
    void DeleteItems(); void NewItem();
    void PerformOperations();
    void GetAnyOperationsAborted([MarshalAs(UnmanagedType.Bool)] out bool aborted);
}

[ComVisible(true), Guid("04B0F1A7-9490-44BC-96E1-4296A31252E2"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface IFileOperationProgressSink {
    void StartOperations(); void FinishOperations(int result);
    void PreRenameItem(uint flags, IntPtr item, IntPtr name);
    void PostRenameItem(uint flags, IntPtr item, IntPtr name, int result, IntPtr dest);
    void PreMoveItem(uint flags, IntPtr item, IntPtr folder, IntPtr name);
    void PostMoveItem(uint flags, IntPtr item, IntPtr folder, IntPtr name, int result, IntPtr dest);
    void PreCopyItem(uint flags, IntPtr item, IntPtr folder, IntPtr name);
    void PostCopyItem(uint flags, IntPtr item, IntPtr folder, IntPtr name, int result, IntPtr dest);
    [PreserveSig] int PreDeleteItem(uint flags, IntPtr item);
    void PostDeleteItem(uint flags, IntPtr item, int result, IntPtr dest);
    void PreNewItem(uint flags, IntPtr folder, IntPtr name);
    void PostNewItem(uint flags, IntPtr folder, IntPtr name, IntPtr template, uint attributes, int result, IntPtr dest);
    void UpdateProgress(uint total, uint done);
    void ResetTimer(); void PauseTimer(); void ResumeTimer();
}

[ComVisible(true), ClassInterface(ClassInterfaceType.None)]
public sealed class RecycleOnly : IFileOperationProgressSink {
    const uint Recycle = 0x80; // TSF_DELETE_RECYCLE_IF_POSSIBLE
    bool accepted, completed;
    public int PreDeleteItem(uint flags, IntPtr item) {
        accepted = (flags & Recycle) != 0;
        return accepted ? 0 : unchecked((int)0x80004004); // E_ABORT
    }
    public void PostDeleteItem(uint flags, IntPtr item, int result, IntPtr dest) {
        completed = accepted && result >= 0 && dest != IntPtr.Zero;
    }
    [DllImport("shell32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, PreserveSig = false)]
    static extern void SHCreateItemFromParsingName(string path, IntPtr context, ref Guid id, out IntPtr item);
    public static void Send(string path) {
        var id = new Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE");
        IntPtr item;
        SHCreateItemFromParsingName(path, IntPtr.Zero, ref id, out item);
        try {
            var op = (IFileOperation)Activator.CreateInstance(Type.GetTypeFromCLSID(
                new Guid("3AD05575-8857-4850-9277-11B85BDB8E09")));
            var sink = new RecycleOnly();
            // RECYCLEONDELETE | EARLYFAILURE | NOERRORUI | SILENT | ALLOWUNDO.
            // No NOCONFIRMATION: never auto-accept permanent deletion.
            op.SetOperationFlags(0x80000 | 0x100000 | 0x400 | 4 | 0x40);
            op.DeleteItem(item, sink);
            op.PerformOperations();
            bool aborted;
            op.GetAnyOperationsAborted(out aborted);
            if (aborted || !sink.completed) throw new InvalidOperationException("Recycle not confirmed");
        } finally { Marshal.Release(item); }
    }
    public void StartOperations() {} public void FinishOperations(int result) {}
    public void PreRenameItem(uint flags, IntPtr item, IntPtr name) {}
    public void PostRenameItem(uint flags, IntPtr item, IntPtr name, int result, IntPtr dest) {}
    public void PreMoveItem(uint flags, IntPtr item, IntPtr folder, IntPtr name) {}
    public void PostMoveItem(uint flags, IntPtr item, IntPtr folder, IntPtr name, int result, IntPtr dest) {}
    public void PreCopyItem(uint flags, IntPtr item, IntPtr folder, IntPtr name) {}
    public void PostCopyItem(uint flags, IntPtr item, IntPtr folder, IntPtr name, int result, IntPtr dest) {}
    public void PreNewItem(uint flags, IntPtr folder, IntPtr name) {}
    public void PostNewItem(uint flags, IntPtr folder, IntPtr name, IntPtr template, uint attributes, int result, IntPtr dest) {}
    public void UpdateProgress(uint total, uint done) {}
    public void ResetTimer() {} public void PauseTimer() {} public void ResumeTimer() {}
}
