#!/usr/bin/env python3
"""
Simple script to run tests for the LemmeTube YouTube Downloader.
"""
import subprocess
import sys

def run_tests():
    """Run all tests using pytest."""
    try:
        # Run pytest with verbose output
        result = subprocess.run([
            sys.executable, "-m", "pytest", 
            "-v", 
            "--tb=short"
        ], capture_output=True, text=True)
        
        print("STDOUT:")
        print(result.stdout)
        
        if result.stderr:
            print("STDERR:")
            print(result.stderr)
        
        print(f"Return code: {result.returncode}")
        
        if result.returncode == 0:
            print("All tests passed!")
        else:
            print("Some tests failed.")
            
        return result.returncode
    except Exception as e:
        print(f"Error running tests: {e}")
        return 1

if __name__ == "__main__":
    sys.exit(run_tests())