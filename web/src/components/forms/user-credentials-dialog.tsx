"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useId, useState, type FormEvent } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import type { UserEmailChange, UserPasswordReset, UserRead } from "@/generated/models";
import { coreApi, logout } from "@/lib/api-client";

type Action = "email" | "reset-password";

export function UserCredentialsDialog({ user, action, isSelf }: { user: UserRead; action: Action; isSelf: boolean }) {
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const queryClient = useQueryClient();
  const id = useId();
  const changeEmail = action === "email";
  const title = changeEmail ? "Change email" : "Reset password";

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const value = String(data.get("value"));
    setError("");
    if (changeEmail && value.trim() === user.email) {
      setError("Enter a different email address.");
      return;
    }
    if (!changeEmail && value !== data.get("confirm")) {
      setError("The passwords do not match.");
      return;
    }
    const payload: UserEmailChange | UserPasswordReset = changeEmail ? { email: value.trim() } : { new_password: value };
    setSaving(true);
    try {
      await coreApi(`/v1/tenants/${user.tenant_id}/users/${user.id}/${action}`, {
        method: changeEmail ? "PATCH" : "POST",
        body: JSON.stringify(payload),
      });
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not update the account.");
      setSaving(false);
      return;
    }
    if (isSelf) {
      try { await logout(); } finally { window.location.replace("/login"); }
      return;
    }
    setSaving(false);
    setOpen(false);
    toast.success(changeEmail ? "Sign-in email updated." : "Password reset.");
    void queryClient.invalidateQueries({ queryKey: ["users", user.tenant_id] });
  }

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!saving) { setError(""); setOpen(next); } }}>
      <DialogTrigger asChild><Button variant="outline" size="sm">{title}</Button></DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>
            {user.display_name} ({user.email}). {isSelf ? "You’ll be signed out on all devices." : "This user will be signed out on all devices."}
          </DialogDescription>
        </DialogHeader>
        <form className="space-y-4" onSubmit={submit}>
          {changeEmail ? (
            <div className="space-y-2">
              <Label htmlFor={id}>New email address</Label>
              <Input id={id} name="value" type="email" autoComplete="off" defaultValue={user.email} required />
            </div>
          ) : (
            <>
              <div className="space-y-2">
                <Label htmlFor={id}>New password</Label>
                <Input id={id} name="value" type="password" autoComplete="new-password" minLength={12} maxLength={1024} required />
                <p className="text-xs text-muted-foreground">Use at least 12 characters.</p>
              </div>
              <div className="space-y-2">
                <Label htmlFor={id + "-confirm"}>Confirm new password</Label>
                <Input id={id + "-confirm"} name="confirm" type="password" autoComplete="new-password" required />
              </div>
            </>
          )}
          {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
          <DialogFooter>
            <Button type="button" variant="outline" disabled={saving} onClick={() => setOpen(false)}>Cancel</Button>
            <Button type="submit" disabled={saving}>{saving ? "Saving…" : title}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
