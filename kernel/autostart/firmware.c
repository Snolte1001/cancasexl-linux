/* SPDX-License-Identifier: GPL-2.0-only
 * CANcase XL RAM firmware image: verify it and take it out of vcasexl.sys.
 * The kernel module loads the image into the device; this tool never touches
 * USB. OpenSSL SHA-256, no Python runtime dependency.
 */
#define _POSIX_C_SOURCE 200809L
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>
#include <openssl/evp.h>

#define OFFSET 293728
#define LENGTH 145738
static void die(const char *s) { fprintf(stderr,"CANcase XL: %s (%s)\n",s,strerror(errno)); exit(1); }
static void hash(const unsigned char *p,size_t n,const char *expected){unsigned char d[32];unsigned len=0;char hex[65];if(!EVP_Digest(p,n,d,&len,EVP_sha256(),NULL)||len!=32)die("SHA256 failed");for(int i=0;i<32;i++)sprintf(hex+2*i,"%02x",d[i]);if(strcmp(hex,expected))die("unverified SYS/firmware hash");}
/* Return exactly the verified RAM image, for either supported input format. */
static unsigned char *firmware(const char *path)
{
 FILE *f = fopen(path, "rb");
 long n;
 unsigned char *p;
 if (!f) die("open firmware input");
 if (fseek(f, 0, SEEK_END) || (n = ftell(f)) <= 0 || n > 16*1024*1024)
  die("firmware input size");
 rewind(f);
 p = malloc((size_t)n);
 if (!p || fread(p, 1, (size_t)n, f) != (size_t)n) die("read firmware input");
 if (fclose(f)) die("close firmware input");
 if (n != LENGTH) {
  if (n < OFFSET + LENGTH) die("SYS size");
  hash(p, (size_t)n, "492e96dbee1578cf3344cf6c62956f63354430eea6b30063ec53ce1b0362b0bc");
  memmove(p, p + OFFSET, LENGTH);
 }
 hash(p, LENGTH, "52f448ab740bd1f328cfcd4cafbc142315b938a0ab3ccd968b06f8660a5aba9b");
 return p;
}
static void extract_firmware(const char *input, const char *output)
{
 unsigned char *p = firmware(input);
 /* No overwrite or symlink following for an existing output. */
 int out = open(output, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0644);
 if (out < 0) die("create firmware output");
 size_t done = 0;
 while (done < LENGTH) {
  ssize_t n = write(out, p + done, LENGTH - done);
  if (n < 0 && errno == EINTR) continue;
  if (n <= 0) die("write firmware output");
  done += (size_t)n;
 }
 if (close(out)) die("close firmware output");
 free(p);
 puts("Verified RAM firmware extracted.");
}
int main(int argc, char **argv)
{
 if (argc == 4 && !strcmp(argv[1], "--extract")) {
  extract_firmware(argv[2], argv[3]);
  return 0;
 }
 if (argc == 3 && !strcmp(argv[1], "--check")) {
  free(firmware(argv[2]));
  puts("Firmware hash verified (SYS or raw image)");
  return 0;
 }
 fprintf(stderr, "Usage: %s --check SYS_OR_BIN | --extract SYS_OR_BIN OUTPUT_BIN\n", argv[0]);
 return 2;
}
