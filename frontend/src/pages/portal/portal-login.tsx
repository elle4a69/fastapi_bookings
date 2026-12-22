import React, { useState } from "react";
import { useNavigate } from "react-router-dom";
import { ShieldCheck, ArrowRight, CheckCircle2, Lock, Smartphone, RefreshCw } from "lucide-react";
import { toast } from "sonner";

import { useClientPortal } from "@/context/client-portal-context";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";

export default function PortalLoginPage() {
  const navigate = useNavigate();
  const { sendOtp, verifyOtp, isAuthenticated, tenantSlug, clientApi } = useClientPortal();

  const [identifier, setIdentifier] = useState("");
  const [otpCode, setOtpCode] = useState("");
  const [step, setStep] = useState<"phone" | "otp">("phone");
  const [isSending, setIsSending] = useState(false);
  const [isVerifying, setIsVerifying] = useState(false);
  const [challengeId, setChallengeId] = useState("");
  const [providers, setProviders] = useState<Array<{ id: number; name: string }>>([]);
  const [providerId, setProviderId] = useState("");
  React.useEffect(() => {
    clientApi<{ data: Array<{ id: number; name: string }> }>("/api/portal/auth/providers")
      .then((res) => { setProviders(res.data); if (res.data.length === 1) setProviderId(String(res.data[0].id)); })
      .catch(() => toast.error("Phone verification is currently unavailable."));
  }, [clientApi]);

  // Auto redirect if already signed in
  React.useEffect(() => {
    if (isAuthenticated) {
      navigate("/portal", { replace: true });
    }
  }, [isAuthenticated, navigate]);

  const handleSendOtp = async (targetPhoneOrEmail?: string) => {
    const target = targetPhoneOrEmail || identifier;
    if (!target.trim()) {
      toast.error("Please enter an Australian mobile number.");
      return;
    }

    if (!providerId) { toast.error("Please select a provider."); return; }
    setIsSending(true);
    try {
      const res = await sendOtp(target, Number(providerId));
      if (res.ok) {
        toast.message(res.message);
        setChallengeId(res.challenge_id);
        setOtpCode("");
        setStep("otp");
      } else {
        toast.error(res.message || "Could not send verification code.");
      }
    } catch (err: any) {
      toast.error(err.message || "Failed to request verification code.");
    } finally {
      setIsSending(false);
    }
  };

  const handleVerifyOtp = async (e?: React.FormEvent) => {
    if (e) e.preventDefault();
    if (!otpCode.trim()) {
      toast.error("Please enter the 6-digit verification code.");
      return;
    }

    setIsVerifying(true);
    try {
      const res = await verifyOtp(identifier, otpCode, challengeId, Number(providerId));
      if (res.ok) {
        toast.success("Welcome back!");
        navigate("/portal", { replace: true });
      } else {
        toast.error(res.error || "Invalid verification code.");
      }
    } catch (err: any) {
      toast.error(err.message || "Verification failed.");
    } finally {
      setIsVerifying(false);
    }
  };

  return (
    <div className="min-h-screen bg-gradient-to-b from-slate-50 via-slate-100 to-slate-200 dark:from-slate-950 dark:via-slate-900 dark:to-slate-950 flex flex-col justify-center items-center p-4 sm:p-6">
      <div className="w-full max-w-md space-y-6">
        {/* Branding Header */}
        <div className="text-center space-y-2">
          <div className="inline-flex items-center justify-center w-14 h-14 rounded-2xl bg-primary/10 text-primary mb-2 shadow-sm border border-primary/20">
            <ShieldCheck className="w-7 h-7" />
          </div>
          <h1 className="text-2xl sm:text-3xl font-bold tracking-tight text-foreground">
            Client Portal
          </h1>
          <p className="text-sm text-muted-foreground">
            Access appointments, invoices, and resolve service queries for{" "}
            <span className="font-semibold text-foreground capitalize">{tenantSlug}</span>
          </p>
        </div>

        {/* Auth Card */}
        <Card className="border-border shadow-lg shadow-black/5 backdrop-blur-sm bg-card/95">
          <CardHeader className="space-y-1 pb-4">
            <div className="flex items-center justify-between">
              <CardTitle className="text-lg font-semibold">
                {step === "phone" ? "Sign In with Mobile" : "Enter Verification Code"}
              </CardTitle>
              <Badge variant="outline" className="text-xs bg-muted/50">
                Passwordless OTP
              </Badge>
            </div>
            <CardDescription className="text-xs sm:text-sm">
              {step === "phone"
                ? "Enter your Australian mobile number and select a provider to receive a one-time code."
                : `Enter the 6-digit code sent to ${identifier}`}
            </CardDescription>
          </CardHeader>

          <CardContent className="space-y-4">
            {step === "phone" ? (
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  handleSendOtp();
                }}
                className="space-y-4"
              >
                <div className="space-y-2">
                  <Label htmlFor="identifier" className="text-xs font-medium">
                    Australian mobile number
                  </Label>
                  <div className="relative">
                    <Smartphone className="absolute left-3 top-2.5 h-4 w-4 text-muted-foreground" />
                    <Input
                      id="identifier"
                      type="text"
                      placeholder="04xx xxx xxx"
                      value={identifier}
                      onChange={(e) => setIdentifier(e.target.value)}
                      className="pl-9 text-sm"
                      required
                      autoFocus
                    />
                  </div>
                </div>

                <div className="space-y-2">
                  <Label htmlFor="portal-provider">Provider</Label>
                  <select id="portal-provider" value={providerId} onChange={(e) => setProviderId(e.target.value)}
                    className="w-full h-10 rounded-md border bg-background px-3 text-sm" required>
                    <option value="">Select provider</option>
                    {providers.map((provider) => <option value={provider.id} key={provider.id}>{provider.name}</option>)}
                  </select>
                  {providers.length === 0 && <p className="text-xs text-muted-foreground">Phone sign-in is unavailable. Please contact the business.</p>}
                </div>
                <Button
                  type="submit"
                  className="w-full font-medium"
                  disabled={isSending || providers.length === 0}
                >
                  {isSending ? (
                    <>
                      <RefreshCw className="w-4 h-4 mr-2 animate-spin" />
                      Dispatching Code...
                    </>
                  ) : (
                    <>
                      Send 6-Digit Code
                      <ArrowRight className="w-4 h-4 ml-2" />
                    </>
                  )}
                </Button>
              </form>
            ) : (
              <form onSubmit={handleVerifyOtp} className="space-y-4">
                <div className="space-y-2">
                  <div className="flex justify-between items-center">
                    <Label htmlFor="otpCode" className="text-xs font-medium">
                      6-Digit Security Code
                    </Label>
                    <button
                      type="button"
                      onClick={() => setStep("phone")}
                      className="text-xs text-primary hover:underline"
                    >
                      Change Number
                    </button>
                  </div>
                  <div className="relative">
                    <Lock className="absolute left-3 top-2.5 h-4 w-4 text-muted-foreground" />
                    <Input
                      id="otpCode"
                      type="text"
                      maxLength={6}
                      placeholder="000000"
                      value={otpCode}
                      onChange={(e) => setOtpCode(e.target.value.replace(/\D/g, ""))}
                      className="pl-9 tracking-widest text-center text-lg font-mono"
                      required
                      autoFocus
                    />
                  </div>

                </div>

                <Button
                  type="submit"
                  className="w-full font-medium"
                  disabled={isVerifying}
                >
                  {isVerifying ? (
                    <>
                      <RefreshCw className="w-4 h-4 mr-2 animate-spin" />
                      Verifying...
                    </>
                  ) : (
                    <>
                      Verify & Sign In
                      <CheckCircle2 className="w-4 h-4 ml-2" />
                    </>
                  )}
                </Button>
              </form>
            )}

          </CardContent>

          <CardFooter className="flex justify-center border-t py-3 bg-muted/20">
            <p className="text-[11px] text-muted-foreground text-center">
              Secured with SMS verification.
            </p>
          </CardFooter>
        </Card>
      </div>
    </div>
  );
}
